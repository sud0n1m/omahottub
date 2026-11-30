import sys,tempfile,threading,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
import backup,trigger

class ParseSignalTest(unittest.TestCase):
    def test_prepare_for_sleep_only_triggers_on_wake(self):
        hdr="signal time=1.0 sender=:1.1 -> path=/org/freedesktop/login1; interface=org.freedesktop.login1.Manager; member=PrepareForSleep"
        self.assertEqual(trigger.parse_signal_event(hdr,['   boolean false']),'wake')
        self.assertIsNone(trigger.parse_signal_event(hdr,['   boolean true']))

    def test_networkmanager_state_changed(self):
        hdr="signal time=1.0 sender=:1.2 -> path=/org/freedesktop/NetworkManager; interface=org.freedesktop.NetworkManager; member=StateChanged"
        self.assertEqual(trigger.parse_signal_event(hdr,['   uint32 70']),'network')
        self.assertEqual(trigger.parse_signal_event(hdr,['   uint32 60']),'network')
        self.assertIsNone(trigger.parse_signal_event(hdr,['   uint32 40']))
        self.assertIsNone(trigger.parse_signal_event(hdr,['   uint32 20']))

    def test_match_rules_use_dbus_properties(self):
        self.assertTrue(any("interface='org.freedesktop.DBus.Properties'" in r and "path='/org/freedesktop/NetworkManager'" in r for r in trigger.MATCH_RULES))
        self.assertTrue(any("interface='org.freedesktop.DBus.Properties'" in r and "path='/org/freedesktop/UPower'" in r for r in trigger.MATCH_RULES))

    def test_networkmanager_properties_changed(self):
        hdr="signal time=1.0 sender=:1.2 -> path=/org/freedesktop/NetworkManager; interface=org.freedesktop.DBus.Properties; member=PropertiesChanged"
        self.assertEqual(trigger.parse_signal_event(hdr,['   string "org.freedesktop.NetworkManager"','   array [','      dict entry(','         string "Connectivity"','         variant             uint32 4','      )','   ]','   array [',']']),'network')
        self.assertIsNone(trigger.parse_signal_event(hdr,['   string "org.freedesktop.NetworkManager"','   array [','      dict entry(','         string "Connectivity"','         variant             uint32 2','      )','   ]']))
        self.assertEqual(trigger.parse_signal_event(hdr,['   string "org.freedesktop.NetworkManager"','   array [','      dict entry(','         string "Metered"','         variant             uint32 4','      )','   ]']),'unmetered')
        self.assertIsNone(trigger.parse_signal_event(hdr,['   string "org.freedesktop.NetworkManager"','   array [','      dict entry(','         string "Metered"','         variant             uint32 1','      )','   ]']))

    def test_upower_ac_plugged_triggers_only_on_false_on_battery(self):
        hdr="signal time=1.0 sender=:1.3 -> path=/org/freedesktop/UPower; interface=org.freedesktop.DBus.Properties; member=PropertiesChanged"
        self.assertEqual(trigger.parse_signal_event(hdr,['   string "org.freedesktop.UPower"','   array [','      dict entry(','         string "OnBattery"','         variant             boolean false','      )','   ]']),'power')
        self.assertIsNone(trigger.parse_signal_event(hdr,['   string "org.freedesktop.UPower"','   array [','      dict entry(','         string "OnBattery"','         variant             boolean true','      )','   ]']))

class TriggerControllerTest(unittest.TestCase):
    def test_debounce_coalesces_bursts_and_enforces_cooldown(self):
        fired=[];clock={'now':100.0};done=threading.Event()
        def start(reason):
            fired.append(reason);done.set()
        ctrl=trigger.TriggerController(debounce_s=0.05,cooldown_s=120.0,config_fn=lambda:{'profile':'p'},
            start_fn=start,now_fn=lambda:clock['now'],check_fn=lambda c:True)
        try:
            ctrl.notify('wake');ctrl.notify('network');ctrl.notify('power')
            self.assertTrue(done.wait(timeout=2))
            self.assertEqual(fired,['power'])
            done.clear();clock['now']=150.0
            ctrl.notify('network');ctrl._fire()
            self.assertEqual(fired,['power'])
            clock['now']=230.0
            ctrl.notify('network');ctrl._fire()
            self.assertEqual(fired,['power','network'])
        finally:
            ctrl.stop()

    def test_should_trigger_gates_cleanup_due_power_metered_and_busy(self):
        with tempfile.TemporaryDirectory() as d,patch.object(backup,'STATE',Path(d)):
            c={'profile':'p','require_ac':True,'skip_metered':True,'targets':[{'profile':'p','receipt':'last-success.json'}]}
            with patch.object(backup,'due',return_value=True),patch.object(backup,'power_ok',return_value=True),patch.object(backup,'is_metered',return_value=False):
                self.assertTrue(trigger.should_trigger(c))
                with patch.object(backup,'is_metered',return_value=True):
                    self.assertFalse(trigger.should_trigger(c))
                with patch.object(backup,'power_ok',return_value=False):
                    self.assertFalse(trigger.should_trigger(c))
                with patch.object(backup,'due',return_value=False):
                    self.assertFalse(trigger.should_trigger(c))
                (Path(d)/'cleanup-needed.json').write_text('{}')
                self.assertFalse(trigger.should_trigger(c))

if __name__=='__main__':unittest.main()
