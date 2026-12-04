import logging
import sys
import sounddevice as sd

class AudioDevicesConfig:
    def __init__(self):
        self.master1_enabled = True
        self.master1_device_id = -1
        self.master1_volume = 100
        self.master1_use_dsp = True

        self.monitor_enabled = True
        self.monitor_device_id = -1
        self.monitor_volume = 80

        self.ducking_active = True
        self.ducking_attenuation_pct = 30

        for i in range(1, 4):
            setattr(self, f"mic{i}_active", False)
            setattr(self, f"mic{i}_device_id", -1)
            setattr(self, f"mic{i}_volume", 100)
            setattr(self, f"mic{i}_use_dsp", True)

            setattr(self, f"line{i}_active", False)
            setattr(self, f"line{i}_device_id", -1)
            setattr(self, f"line{i}_volume", 100)
            setattr(self, f"line{i}_use_dsp", True)

    def get_output_devices(self):
        devs = []
        try:
            for idx, dev in enumerate(sd.query_devices()):
                if dev['max_output_channels'] > 0:
                    devs.append((idx, f"{idx}: {dev['name']}"))
        except Exception:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            pass
        return devs if devs else [(-1, "Predeterminado del sistema")]

    def get_input_devices(self):
        devs = []
        try:
            for idx, dev in enumerate(sd.query_devices()):
                if dev['max_input_channels'] > 0:
                    devs.append((idx, f"{idx}: {dev['name']}"))
        except Exception:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            pass
        return devs if devs else [(-1, "Predeterminado del sistema")]

audio_config = AudioDevicesConfig()
