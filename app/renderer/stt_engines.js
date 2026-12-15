// The speech engines, for every picker. core: connor/config.py SttEngine.
export const STT_ENGINES = [['whisper', 'Whisper (local, GPU)'], ['azure', 'Azure Speech (cloud, live partials)'],
  ['webspeech', 'Browser speech (Chrome, cloud, live partials)'], ['parakeet', 'Parakeet (local, CPU, English only)'],
  ['parakeet_gpu', 'Parakeet GPU (local, light on the CPU, English only)']];
