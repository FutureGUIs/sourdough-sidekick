"""Tests for the 1.9.1 review fixes, with a mocked Home Assistant framework."""
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).parents[1] / 'custom_components/sourdough_sidekick'
PACKAGE = '_sidekick_review_test'
pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = pkg


def load(name):
    spec = importlib.util.spec_from_file_location(PACKAGE + '.' + name, ROOT / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sidekick = load('sidekick')
errors = load('errors')
STATE_TIME = sidekick.STATE_TIME_KEY


class HAError(Exception):
    pass


class Entity:
    def async_write_ha_state(self):
        pass


def _module(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


dispatcher_send = MagicMock()
fake = {
    'homeassistant': _module('homeassistant'),
    'homeassistant.components': _module('homeassistant.components'),
    'homeassistant.components.update': _module(
        'homeassistant.components.update', UpdateEntity=Entity,
        UpdateEntityFeature=types.SimpleNamespace(INSTALL=1, PROGRESS=2),
        UpdateDeviceClass=types.SimpleNamespace(FIRMWARE='firmware'),
    ),
    'homeassistant.exceptions': _module('homeassistant.exceptions', HomeAssistantError=HAError),
    'homeassistant.core': _module('homeassistant.core', callback=lambda f: f, HomeAssistant=object),
    'homeassistant.config_entries': _module('homeassistant.config_entries', ConfigEntry=object),
    'homeassistant.helpers': _module('homeassistant.helpers'),
    'homeassistant.helpers.dispatcher': _module(
        'homeassistant.helpers.dispatcher',
        async_dispatcher_connect=MagicMock(), async_dispatcher_send=dispatcher_send,
    ),
    'homeassistant.helpers.issue_registry': _module(
        'homeassistant.helpers.issue_registry',
        async_create_issue=MagicMock(), async_delete_issue=MagicMock(),
        IssueSeverity=types.SimpleNamespace(WARNING='warning'),
    ),
    'homeassistant.helpers.aiohttp_client': _module(
        'homeassistant.helpers.aiohttp_client', async_get_clientsession=MagicMock(),
    ),
    'homeassistant.util': _module('homeassistant.util'),
    'homeassistant.util.dt': _module(
        'homeassistant.util.dt', utcnow=lambda: sidekick.parse_time('2026-12-14T12:00:00Z'),
    ),
    'aiohttp': _module(
        'aiohttp', ClientError=OSError, ClientResponseError=OSError, ClientSession=object,
        ClientWebSocketResponse=object, ClientTimeout=lambda **k: k,
        WSMsgType=types.SimpleNamespace(TEXT=1, ERROR=2, CLOSE=3, CLOSED=4),
    ),
    'homeassistant.helpers.config_entry_oauth2_flow': _module(
        'homeassistant.helpers.config_entry_oauth2_flow', OAuth2Session=object,
    ),
}
fake['homeassistant.util'].dt = fake['homeassistant.util.dt']
with patch.dict(sys.modules, fake):
    update = load('update')
    ws_client = load('ws_client')
    api_module = load('api')

SK = 'sk1'
TIMER = {
    'serviceId': 'feed', 'serviceType': 'cloud.smarthq.service.cycletimer',
    'domainType': 'cloud.smarthq.domain.feed', 'serviceDeviceType': 'cloud.smarthq.device.sourdoughstarter',
    'state': {'secondsRemaining': 600, 'active': True}, 'lastStateTime': '2026-12-14T11:50:00Z',
}


class TestMergeServiceStates(unittest.TestCase):
    def test_keeps_metadata_and_new_anchor(self):
        services = {'s': {'serviceType': 't', 'config': {'a': 1}, STATE_TIME: 'old', 'secondsRemaining': 5}}
        fresh = {'serviceType': 't', 'secondsRemaining': 3, STATE_TIME: 'new'}
        self.assertTrue(sidekick.merge_service_states(services, 's', fresh))
        self.assertEqual(services['s'][STATE_TIME], 'new')
        self.assertEqual(services['s']['config'], {'a': 1})

    def test_reading_without_anchor_drops_old_anchor(self):
        services = {'s': {'secondsRemaining': 5, STATE_TIME: 'old'}}
        sidekick.merge_service_states(services, 's', {'secondsRemaining': 3})
        self.assertNotIn(STATE_TIME, services['s'])

    def test_unchanged_reading_reports_no_change(self):
        services = {'s': {'mode': 'x', STATE_TIME: 't'}}
        self.assertFalse(sidekick.merge_service_states(services, 's', {'mode': 'x', STATE_TIME: 't'}))


class TestOffsetConversion(unittest.TestCase):
    def test_offset_is_a_difference_not_a_temperature(self):
        self.assertEqual(sidekick.offset_to_display(-10, False), -6)
        self.assertEqual(sidekick.offset_to_display(10, False), 6)
        self.assertEqual(sidekick.offset_to_display(0, False), 0)
        self.assertEqual(sidekick.offset_to_display(7, True), 7)

    def test_offset_back_to_fahrenheit(self):
        self.assertEqual(sidekick.offset_to_fahrenheit(-6, False), -11)
        self.assertEqual(sidekick.offset_to_fahrenheit(5, False), 9)
        self.assertEqual(sidekick.offset_to_fahrenheit(4, True), 4)


class TestFirmwareRefreshKeepsTimers(unittest.IsolatedAsyncioTestCase):
    async def test_firmware_refresh_merges_instead_of_replacing(self):
        firmware = {
            'serviceId': 'fw', 'serviceType': sidekick.FIRMWARE, 'domainType': 'cloud.smarthq.domain.firmware',
            'serviceDeviceType': 'cloud.smarthq.device.wifi', 'supportedCommands': [],
            'state': {'upgradeStatus': 'cloud.smarthq.type.upgrade.idle', 'versionCurrent': 'P1'},
        }
        item = {'deviceType': sidekick.SIDEKICK_DEVICE_TYPE, 'services': [firmware, TIMER], 'presence': 'ONLINE'}
        store = {SK: {'snapshot': {'services': {
            'feed': {**sidekick.service_state_from_item(TIMER), 'pushed_only': True},
        }}}}
        api = types.SimpleNamespace(async_get_device_item=AsyncMock(return_value=item))
        entry = types.SimpleNamespace(entry_id='e', runtime_data={'api': api, 'store': store})
        entity = update.SmartHQFirmwareUpdate(types.SimpleNamespace(data={}), entry, SK, item, firmware)
        await entity.async_update()
        feed = store[SK]['snapshot']['services']['feed']
        self.assertEqual(sidekick.parse_time(feed[STATE_TIME]), sidekick.parse_time(TIMER['lastStateTime']))
        self.assertTrue(feed['pushed_only'])
        self.assertIsNotNone(sidekick.timer_target('cloud.smarthq.domain.feed', feed, None))


class TestWebsocketMessages(unittest.TestCase):
    def setUp(self):
        dispatcher_send.reset_mock()
        self.hass = types.SimpleNamespace(bus=types.SimpleNamespace(async_fire=MagicMock()))
        self.store = {SK: {'settings': [{'id': 'r1', 'current': True}], 'snapshot': {'services': {}, 'index': {}}}}
        self.ws = ws_client.SmartHQWebsocket(
            self.hass, entry=MagicMock(), api=None, store=self.store, device_ids=[SK],
        )

    def test_other_appliances_are_ignored(self):
        self.ws._on_message({'kind': 'publish#service', 'deviceId': 'oven', 'services': [TIMER]})
        self.ws._on_message({'kind': 'publish#presence', 'deviceId': 'fridge', 'presence': 'ONLINE'})
        self.ws._on_message({'kind': 'publish#alert', 'deviceId': 'oven', 'alertType': 'cloud.smarthq.alert.x'})
        self.assertEqual(list(self.store), [SK])
        dispatcher_send.assert_not_called()
        self.hass.bus.async_fire.assert_not_called()

    def test_service_push_updates_store_with_anchor(self):
        self.ws._on_message({'kind': 'publish#service', 'deviceId': SK, 'services': [TIMER]})
        state = self.store[SK]['snapshot']['services']['feed']
        self.assertEqual(state['secondsRemaining'], 600)
        self.assertEqual(state[STATE_TIME], TIMER['lastStateTime'])
        self.assertEqual(
            self.store[SK]['snapshot']['index'][('cloud.smarthq.service.cycletimer', 'cloud.smarthq.domain.feed')],
            'feed',
        )
        dispatcher_send.assert_called_once()

    def test_text_presence_is_stored_where_entities_read_it(self):
        self.ws._on_message({'kind': 'publish#presence', 'deviceId': SK, 'presence': 'OFFLINE'})
        self.assertEqual(self.store[SK]['presence'], {'presence': 'OFFLINE'})

    def test_setting_push_updates_value(self):
        self.ws._on_message({'kind': 'device#setting', 'deviceId': SK, 'body': {'id': 'r1', 'enabled': False}})
        self.assertFalse(self.store[SK]['settings'][0]['current'])

    def test_alert_push_records_and_fires_event(self):
        self.ws._on_message({
            'kind': 'publish#alert', 'deviceId': SK,
            'body': {'alertType': 'cloud.smarthq.alert.crock.full', 'timestamp': 't'},
        })
        alert = self.store[SK]['alerts']['cloud.smarthq.alert.crock.full']
        self.assertTrue(alert['active'])
        self.hass.bus.async_fire.assert_called_once()
        self.assertEqual(self.hass.bus.async_fire.call_args[0][0], 'sourdough_sidekick_alert')


class TestWebsocketReauth(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_credentials_start_reauth_instead_of_retrying(self):
        entry = MagicMock()
        api = types.SimpleNamespace(
            async_get_websocket_endpoint=AsyncMock(side_effect=errors.SmartHQError('x', status=401)),
        )
        ws = ws_client.SmartHQWebsocket(MagicMock(), entry=entry, api=api, store={}, device_ids=[SK])
        await ws._runner()  # returns instead of looping forever
        entry.async_start_reauth.assert_called_once()
        api.async_get_websocket_endpoint.assert_awaited_once()


class TestSettingUpdate(unittest.IsolatedAsyncioTestCase):
    def make_api(self, outcomes):
        api = api_module.SmartHQApi(MagicMock(), MagicMock())
        calls = []

        async def request(method, url, **kwargs):
            calls.append((method, next(iter(set(kwargs['json']) - {'kind'}))))
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        api._request_json = request
        return api, calls

    async def test_wrong_body_moves_on_and_success_is_remembered(self):
        api, calls = self.make_api([errors.SmartHQError('bad', 400), {}, {}])
        await api.async_set_setting('d', 'r', True)
        self.assertEqual(calls, [('PUT', 'current'), ('PATCH', 'current')])
        await api.async_set_setting('d', 'r', False)
        self.assertEqual(calls[-1], ('PATCH', 'current'))

    async def test_other_errors_stop_immediately(self):
        api, calls = self.make_api([errors.SmartHQError('forbidden', 403)])
        with self.assertRaises(errors.SmartHQError):
            await api.async_set_setting('d', 'r', True)
        self.assertEqual(len(calls), 1)

    async def test_all_rejected_raises(self):
        api, calls = self.make_api([errors.SmartHQError('bad', 400)] * 6)
        with self.assertRaises(errors.SmartHQError):
            await api.async_set_setting('d', 'r', True)
        self.assertEqual(len(calls), 6)
        self.assertTrue(all(url_method in ('PUT', 'PATCH') for url_method, _ in calls))


class TestAuthErrors(unittest.TestCase):
    def test_only_401_or_refresh_failure_is_auth(self):
        self.assertTrue(errors.is_auth_error(errors.SmartHQError('x', status=401)))
        self.assertTrue(errors.is_auth_error(errors.SmartHQAuthError('x', status=400)))
        self.assertFalse(errors.is_auth_error(errors.SmartHQError('x', status=403)))
        self.assertFalse(errors.is_auth_error(errors.SmartHQError('x')))


if __name__ == '__main__':
    unittest.main()
