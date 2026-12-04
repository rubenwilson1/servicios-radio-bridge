# Servicios de Radio Broadcaster v1.0

Automatizador de radio con motor SoundDevice/PortAudio, SoundFile y NumPy, codificación mediante FFmpeg (instalado por el usuario) y soporte de accesibilidad NVDA.

## Requisitos
- Windows 10/11 de 64 bits.
- Python 3.11 para ejecutar desde el código fuente.
- FFmpeg instalado aparte (no se incluye en el paquete) para codificación y streaming.

## Compilación
GitHub Actions compila automáticamente al subir a main. También se puede iniciar manualmente desde Actions. El resultado es una carpeta portátil con el ejecutable y sus dependencias, sin instalar Python en el equipo de destino.
