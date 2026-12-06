"""零摩擦语音备注：全局热键录音 → 本地 Whisper 转写。

为什么需要：让用户在切换任务前用 3 秒说一句话（"先去查接口报错，回来改第三章"），
既是无需手动打字的意图声明，也是封存时的最高质量语义线索。

默认关闭（config: collect.voice_enabled = false），因为需要额外依赖
（sounddevice / pyaudio + faster-whisper），且麦克风权限是强隐私敏感项。
"""

from __future__ import print_function

import os
import tempfile
import time

try:
    import sounddevice as sd
    import numpy as np
    SOUND_AVAILABLE = True
except Exception:
    sd = None
    np = None
    SOUND_AVAILABLE = False

try:
    from faster_whisper import WhisperModel
    WHISPER_AVAILABLE = True
except Exception:
    WhisperModel = None
    WHISPER_AVAILABLE = False


def is_available():
    return SOUND_AVAILABLE and WHISPER_AVAILABLE


class VoiceNoteRecorder(object):
    """录音 → 转写 → 文本。"""

    def __init__(self, model_name="base", sample_rate=16000, max_seconds=15):
        self.sample_rate = sample_rate
        self.max_seconds = max_seconds
        self._model = None
        self._model_name = model_name
        self.available = is_available()

    # ------------------------------------------------------------------
    def _ensure_model(self):
        if self._model is None and WHISPER_AVAILABLE:
            try:
                self._model = WhisperModel(self._model_name, device="cpu", compute_type="int8")
            except Exception as exc:
                print("[anchor] Whisper 模型加载失败: %s" % exc)
                self.available = False
        return self._model

    def record(self, max_seconds=None):
        """录音并返回 (wav_path, duration_sec)。失败返回 (None, 0)。"""
        if not SOUND_AVAILABLE:
            return None, 0.0
        max_seconds = max_seconds or self.max_seconds
        frames = int(self.sample_rate * max_seconds)
        try:
            recording = sd.rec(frames, samplerate=self.sample_rate, channels=1)
            sd.wait()
        except Exception as exc:
            print("[anchor] 录音失败: %s" % exc)
            return None, 0.0
        try:
            data = np.squeeze(recording)
            if np.max(np.abs(data)) < 0.001:
                return None, 0.0  # 静音
            duration = len(data) / float(self.sample_rate)
            path = os.path.join(tempfile.gettempdir(),
                                "anchor_voice_%d.wav" % int(time.time() * 1000))
            import wave

            with wave.open(path, "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(self.sample_rate)
                handle.writeframes((data * 32767).astype(np.int16).tobytes())
            return path, duration
        except Exception as exc:
            print("[anchor] 音频处理失败: %s" % exc)
            return None, 0.0

    def transcribe(self, wav_path, language=None):
        """转写为文本。失败返回 ''。"""
        model = self._ensure_model()
        if model is None or not wav_path:
            return ""
        try:
            segments, _ = model.transcribe(wav_path, language=language, vad_filter=True)
            text = " ".join(segment.text.strip() for segment in segments).strip()
            return text
        except Exception as exc:
            print("[anchor] 语音转写失败: %s" % exc)
            return ""

    def record_and_transcribe(self, max_seconds=None, language=None):
        """一次性录音 + 转写，返回 (text, duration_sec, wav_path)。"""
        wav_path, duration = self.record(max_seconds)
        if not wav_path:
            return "", 0.0, None
        text = self.transcribe(wav_path, language)
        try:
            if os.path.exists(wav_path):
                os.remove(wav_path)
        except OSError:
            pass
        return text, duration, None


class HotkeyRecorder(object):
    """全局热键触发录音（后台线程）。

    用 pynput（可选依赖）监听组合键；若不可用则退化为「由 CLI 命令触发」。
    """

    def __init__(self, recorder, key_combo="ctrl+alt+v", on_transcribed=None):
        self.recorder = recorder
        self.key_combo = key_combo
        self.on_transcribed = on_transcribed
        self._listener = None
        self._pressed = set()

    def start(self):
        try:
            from pynput import keyboard
        except Exception:
            return False

        wanted = set(self.key_combo.split("+"))
        wanted = set(k.lower() for k in wanted)

        def on_press(key):
            try:
                name = getattr(key, "char", None) or getattr(key, "name", "")
                self._pressed.add(str(name).lower())
                if wanted.issubset(self._pressed):
                    self._pressed.clear()
                    self._trigger()
            except Exception:
                pass

        def on_release(key):
            try:
                name = getattr(key, "char", None) or getattr(key, "name", "")
                self._pressed.discard(str(name).lower())
            except Exception:
                pass

        self._listener = keyboard.Listener(on_press=on_press, on_release=on_release)
        self._listener.daemon = True
        self._listener.start()
        return True

    def stop(self):
        if self._listener:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None

    def _trigger(self):
        text, duration, _ = self.recorder.record_and_transcribe()
        if text and self.on_transcribed:
            try:
                self.on_transcribed({"text": text, "ts": time.time(), "duration": duration})
            except Exception as exc:
                print("[anchor] 语音回调异常: %s" % exc)
