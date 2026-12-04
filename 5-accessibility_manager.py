import os
import sys
import struct
import ctypes


class AccessibilityManager:
    def __init__(self):
        self.announce_end_of_track = True
        self.end_warning_seconds = 5
        self._nvda = None
        self._jaws = None
        self._ao2 = None
        self._sapi = None
        self._init_speech()

    def _find_nvda_dll_candidates(self):
        is_64 = (struct.calcsize("P") * 8 == 64)
        dll_names = (
            ["nvdaControllerClient64.dll", "nvdaControllerClient.dll"]
            if is_64
            else ["nvdaControllerClient32.dll", "nvdaControllerClient.dll"]
        )

        search_dirs = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            search_dirs.append(meipass)
            search_dirs.append(os.path.join(meipass, "accessible_output2", "lib"))

        if getattr(sys, "frozen", False):
            exe_dir = os.path.dirname(sys.executable)
            search_dirs.append(exe_dir)
            search_dirs.append(os.path.join(exe_dir, "accessible_output2", "lib"))

        here_dir = os.path.dirname(os.path.abspath(__file__))
        search_dirs.append(here_dir)
        search_dirs.append(os.getcwd())

        try:
            import accessible_output2
            ao2_dir = os.path.dirname(os.path.abspath(accessible_output2.__file__))
            search_dirs.append(os.path.join(ao2_dir, "lib"))
        except Exception:
            pass

        search_dirs.extend([
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "NVDA"),
            os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "NVDA"),
        ])

        candidates = []
        seen = set()
        for d in search_dirs:
            if not d:
                continue
            for name in dll_names:
                p = os.path.normpath(os.path.join(d, name))
                if p not in seen:
                    seen.add(p)
                    candidates.append(p)
        return candidates

    def _init_speech(self):
        for p in self._find_nvda_dll_candidates():
            if os.path.exists(p):
                try:
                    lib = ctypes.windll.LoadLibrary(p)
                    if hasattr(lib, "nvdaController_testIfRunning") and hasattr(lib, "nvdaController_speakText"):
                        lib.nvdaController_testIfRunning.restype = ctypes.c_int
                        lib.nvdaController_speakText.argtypes = [ctypes.c_wchar_p]
                        lib.nvdaController_speakText.restype = ctypes.c_int
                        if hasattr(lib, "nvdaController_cancelSpeech"):
                            lib.nvdaController_cancelSpeech.restype = ctypes.c_int
                        self._nvda = lib
                        break
                except Exception:
                    pass

        try:
            import accessible_output2.outputs.auto
            self._ao2 = accessible_output2.outputs.auto.Auto()
        except Exception:
            self._ao2 = None

        try:
            import win32com.client
            self._jaws = win32com.client.Dispatch("FreedomSci.JawsApi")
        except Exception:
            self._jaws = None

        try:
            import win32com.client
            self._sapi = win32com.client.Dispatch("SAPI.SpVoice")
        except Exception:
            self._sapi = None

    def _is_jaws_running(self) -> bool:
        try:
            return ctypes.windll.user32.FindWindowW("JFWUI2", None) != 0
        except Exception:
            return False

    def speak_player(self, message: str, interrupt: bool = False, reader_only: bool = False):
        if message is None:
            return
        text = str(message).strip()
        if not text:
            return

        # 1. NVDA directo (siempre comprueba en vivo si NVDA está activo)
        if self._nvda:
            try:
                if self._nvda.nvdaController_testIfRunning() == 0:
                    if interrupt and hasattr(self._nvda, "nvdaController_cancelSpeech"):
                        self._nvda.nvdaController_cancelSpeech()
                    res = self._nvda.nvdaController_speakText(text)
                    if res == 0:
                        return
            except Exception:
                pass

        # 2. JAWS solo si realmente está abierto en pantalla
        if self._jaws and self._is_jaws_running():
            try:
                self._jaws.SayString(text, not interrupt)
                return
            except Exception:
                pass

        # Consultar el lector activo en cada aviso, sin seleccionar SAPI como lector.
        if self._ao2:
            try:
                out = self._ao2.get_first_available_output()
                if out is not None:
                    identity = (type(out).__module__ + "." + type(out).__name__).lower()
                    if not any(name in identity for name in ("sapi", "speechd", "speechdispatcher", "espeak")):
                        out.speak(text, interrupt=interrupt)
                        return
            except Exception:
                pass

        if reader_only:
            return

        # 4. SAPI5 directo como respaldo
        if self._sapi:
            try:
                flags = 1 | (2 if interrupt else 0)
                self._sapi.Speak(text, flags)
                return
            except Exception:
                pass

        print(f"[ACCESSIBILITY]: {text}")

    def play_warning_beep(self, volume=50):
        volume = max(0, min(100, int(volume)))
        if not volume:
            return
        try:
            import math
            from PySide6.QtCore import QByteArray, QBuffer, QIODevice
            from PySide6.QtMultimedia import QAudioFormat, QAudioSink
            if getattr(self, "_beep_sink", None):
                self._beep_sink.stop()
            rate = 48000
            samples = struct.pack("<" + "h" * 5760, *(int(12000 * math.sin(2 * math.pi * 880 * i / rate) * min(1, i / 240, (5759-i) / 240)) for i in range(5760)))
            fmt = QAudioFormat()
            fmt.setSampleRate(rate)
            fmt.setChannelCount(1)
            fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
            self._beep_buffer = QBuffer()
            self._beep_buffer.setData(QByteArray(samples))
            self._beep_buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            self._beep_sink = QAudioSink(fmt)
            self._beep_sink.setVolume(volume / 100.0)
            self._beep_sink.start(self._beep_buffer)
        except Exception as exc:
            print(f"[ACCESSIBILITY] Error de pitido: {exc}")

    def announce_warning(self, message, mode="reader", interrupt=False, beep_volume=50):
        if mode in ("beep", "beep_voice"):
            self.play_warning_beep(beep_volume)
        if mode == "reader":
            self.speak_player(message, interrupt=interrupt, reader_only=True)
        elif mode in ("voice", "beep_voice"):
            if self._sapi:
                try:
                    self._sapi.Speak(str(message), 1 | (2 if interrupt else 0))
                    return
                except Exception:
                    pass
            try:
                from PySide6.QtTextToSpeech import QTextToSpeech
                if not getattr(self, "_warning_tts", None):
                    self._warning_tts = QTextToSpeech()
                if interrupt:
                    self._warning_tts.stop()
                self._warning_tts.say(str(message))
            except Exception:
                print(f"[ACCESSIBILITY]: {message}")

    def speak(self, message: str, interrupt: bool = False):
        self.speak_player(message, interrupt=interrupt)
accessibility = AccessibilityManager()