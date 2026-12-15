/** Gateway environment variables Studio knows how to explain. */

export interface EnvVar {
  key: string;
  label: string;
  hint?: string;
  kind?: "text" | "secret" | "number" | "select";
  options?: { value: string; label: string }[];
  placeholder?: string;
}

export interface EnvGroup {
  id: string;
  title: string;
  lead?: string;
  vars: EnvVar[];
}

export const ENV_GROUPS: EnvGroup[] = [
  {
    id: "connection",
    title: "接続と認証",
    lead: "機体（ESP32）とゲートウェイの間の WebSocket と、MCP クライアント向けの HTTP の設定です。",
    vars: [
      {
        key: "STACKCHAN_TOKEN",
        label: "トークン",
        kind: "secret",
        hint: "機体の NVS（websocket.token）と同じ値にします。HTTP の MCP クライアントも Bearer でこの値を送ります。LAN に公開するときは必須です。",
      },
      {
        key: "BEARER_TOKEN",
        label: "トークン（旧名）",
        kind: "secret",
        hint: "STACKCHAN_TOKEN が空のときだけ使われる旧名です。新しく設定するなら STACKCHAN_TOKEN を使ってください。",
      },
      { key: "HOST", label: "WebSocket の待ち受けアドレス", placeholder: "0.0.0.0", hint: "0.0.0.0 で LAN の機体から接続できます。" },
      { key: "WS_PORT", label: "WebSocket ポート", kind: "number", placeholder: "8765" },
      { key: "MCP_HTTP_HOST", label: "MCP HTTP の待ち受けアドレス", placeholder: "127.0.0.1", hint: "既定ではこの PC からだけ接続できます。" },
      { key: "MCP_HTTP_PORT", label: "MCP HTTP ポート", kind: "number", placeholder: "8767" },
      { key: "MCP_HTTP_ALLOWED_HOSTS", label: "許可するホスト", placeholder: "192.168.1.10,stackchan.local:8767", hint: "ループバック以外から MCP HTTP に接続する場合のカンマ区切りの許可リスト。" },
      { key: "STACKCHAN_COMMAND_QUEUE_SIZE", label: "コマンドキューの長さ", kind: "number", placeholder: "32" },
    ],
  },
  {
    id: "camera",
    title: "カメラ",
    vars: [
      { key: "CAPTURE_PORT", label: "撮影受け取りポート", kind: "number", placeholder: "8766", hint: "Wi-Fi 経由のファームウェア更新もこのポートで配ります。" },
      { key: "VISION_HOST", label: "この PC の LAN IP", placeholder: "192.168.1.10", hint: "機体から見たこの PC のアドレス。未設定だと機体が写真を送れません。" },
      { key: "VISION_URL", label: "撮影受け取り URL（全体指定）", placeholder: "https://example.ts.net/capture", hint: "Tailscale Funnel などを使うときだけ。VISION_HOST より優先されます。" },
      { key: "VISION_TOKEN", label: "撮影用トークン", kind: "secret", hint: "未設定なら STACKCHAN_TOKEN を使います。" },
      { key: "STACKCHAN_CAMERA_DATAGRAM_HOST", label: "カメラ UDP の宛先ホスト" },
      { key: "STACKCHAN_FACE_FOLLOW_MODEL", label: "顔追従モデル（ONNX のパス）", hint: "face-follow の追加パッケージが必要です。" },
      {
        key: "STACKCHAN_FACE_FOLLOW_DEVICE",
        label: "顔追従の推論デバイス",
        kind: "select",
        options: [
          { value: "", label: "自動（GPU 版が入っていれば GPU）" },
          { value: "cpu", label: "CPU" },
          { value: "cuda", label: "NVIDIA GPU（face-follow-cuda が必要）" },
        ],
      },
    ],
  },
  {
    id: "tts",
    title: "音声合成（say）",
    lead: "tts 系の追加パッケージが必要です（「起動方法」で選べます）。",
    vars: [
      {
        key: "STACKCHAN_TTS_ENGINE",
        label: "既定のエンジン",
        kind: "select",
        options: [
          { value: "", label: "既定（voicevox）" },
          { value: "voicevox", label: "VOICEVOX" },
          { value: "irodori", label: "Irodori" },
          { value: "edge-tts", label: "Edge TTS" },
          { value: "elevenlabs", label: "ElevenLabs" },
          { value: "fish-audio", label: "Fish Audio" },
        ],
      },
      { key: "STACKCHAN_VOICEVOX_URL", label: "VOICEVOX の URL", placeholder: "http://127.0.0.1:50021" },
      { key: "STACKCHAN_VOICEVOX_DEFAULT_SPEAKER", label: "VOICEVOX 既定の話者 ID", kind: "number" },
      { key: "STACKCHAN_IRODORI_URL", label: "Irodori の URL" },
      { key: "STACKCHAN_IRODORI_KEY", label: "Irodori のキー", kind: "secret" },
      { key: "STACKCHAN_IRODORI_SPEAKER", label: "Irodori の話者" },
      { key: "STACKCHAN_EDGE_TTS_DEFAULT_VOICE", label: "Edge TTS 既定の声", placeholder: "ja-JP-NanamiNeural" },
      { key: "STACKCHAN_ELEVENLABS_KEY", label: "ElevenLabs のキー", kind: "secret" },
      { key: "STACKCHAN_ELEVEN_MODEL", label: "ElevenLabs のモデル" },
      { key: "STACKCHAN_FISH_AUDIO_KEY", label: "Fish Audio のキー", kind: "secret" },
      { key: "STACKCHAN_FISH_AUDIO_MODEL", label: "Fish Audio のモデル" },
      {
        key: "STACKCHAN_TTS_OUTPUT",
        label: "say の声を出す場所",
        kind: "select",
        options: [
          { value: "", label: "既定（ロボット）" },
          { value: "device", label: "ロボットのスピーカー" },
          { value: "speaker", label: "PC のスピーカー（ロボットは口だけ動かす）" },
          { value: "both", label: "両方" },
        ],
      },
      { key: "STACKCHAN_TTS_SPEAKER", label: "PC スピーカー名の一部", placeholder: "PartyBox（空なら既定の出力）" },
      { key: "STACKCHAN_TTS_SPEAKER_DELAY_MS", label: "口パクの遅らせ時間（ミリ秒）", kind: "number", placeholder: "200" },
    ],
  },
  {
    id: "stt",
    title: "音声認識（listen）",
    vars: [
      { key: "STACKCHAN_LISTEN_LANGUAGE", label: "既定の言語", placeholder: "ja" },
      {
        key: "STACKCHAN_FASTER_WHISPER_MODEL",
        label: "faster-whisper のモデル",
        kind: "select",
        options: [
          { value: "", label: "既定（base）" },
          { value: "tiny", label: "tiny" },
          { value: "base", label: "base" },
          { value: "small", label: "small" },
          { value: "medium", label: "medium" },
          { value: "large-v3", label: "large-v3" },
        ],
      },
      {
        key: "STACKCHAN_FASTER_WHISPER_DEVICE",
        label: "faster-whisper の実行先",
        kind: "select",
        options: [
          { value: "", label: "既定（cpu）" },
          { value: "cpu", label: "cpu" },
          { value: "cuda", label: "cuda" },
          { value: "auto", label: "auto" },
        ],
      },
      { key: "STACKCHAN_FASTER_WHISPER_COMPUTE_TYPE", label: "faster-whisper の計算精度", placeholder: "int8" },
      { key: "OPENAI_API_KEY", label: "OpenAI API キー", kind: "secret", hint: "stt-openai を使うときだけ。" },
      { key: "STACKCHAN_OPENAI_WHISPER_MODEL", label: "OpenAI Whisper のモデル" },
      { key: "SONIOX_API_KEY", label: "Soniox API キー", kind: "secret", hint: "Soniox の音声認識を使うときだけ。" },
    ],
  },
  {
    id: "voice",
    title: "音声モード（呼びかけで反応）",
    lead: "ロボットのマイクを聞き続け、名前を呼ばれたら続く言葉をフック URL に送ります。",
    vars: [
      {
        key: "STACKCHAN_VOICE_MODE",
        label: "ゲートウェイと一緒に開始",
        kind: "select",
        options: [
          { value: "", label: "しない" },
          { value: "on", label: "する" },
        ],
      },
      {
        key: "STACKCHAN_VOICE_STT_ENGINE",
        label: "音声認識エンジン",
        kind: "select",
        options: [
          { value: "", label: "自動（Soniox キーがあれば soniox）" },
          { value: "soniox", label: "soniox（クラウド・ストリーミング）" },
          { value: "faster-whisper", label: "faster-whisper（ローカル）" },
          { value: "openai-whisper", label: "openai-whisper（クラウド）" },
        ],
      },
      { key: "STACKCHAN_VOICE_WAKE_WORDS", label: "呼び名（カンマ区切り）", placeholder: "スタックチャン,stack chan" },
      { key: "STACKCHAN_VOICE_HOOK_URL", label: "用件の送り先 URL", placeholder: "http://127.0.0.1:7872/voice" },
      { key: "STACKCHAN_VOICE_HOOK_TOKEN", label: "送り先のトークン", kind: "secret", hint: "未設定なら STACKCHAN_TOKEN を使います。" },
      { key: "STACKCHAN_VOICE_CONVERSATION_S", label: "返事のあと名前なしで話せる秒数", kind: "number", placeholder: "20（0 で無効）" },
      { key: "STACKCHAN_VOICE_ACK_PHRASES", label: "呼ばれた直後の決まった相づち（カンマ区切り）", placeholder: "なし（返事はエージェントに任せる）" },
      { key: "STACKCHAN_VOICE_ENDPOINT_MS", label: "話し終わりとみなす無音（ミリ秒）", kind: "number", placeholder: "エンジンの既定（Soniox は 1000）" },
    ],
  },
  {
    id: "autonomy",
    title: "自律モード（顔を向く・自分から話す）",
    lead: "顔追従を動かし続け、人が来たらあいさつし、数分おきに自分から話します。話す内容は音声モードのフック URL があればそこに任せます。",
    vars: [
      {
        key: "STACKCHAN_AUTONOMY",
        label: "ゲートウェイと一緒に開始",
        kind: "select",
        options: [
          { value: "", label: "しない" },
          { value: "on", label: "する" },
        ],
      },
      {
        key: "STACKCHAN_AUTONOMY_SPEECH",
        label: "話し方",
        kind: "select",
        options: [
          { value: "", label: "フックに任せる（フックがなければ話さない）" },
          { value: "off", label: "話さない（顔追従だけ）" },
        ],
      },
      { key: "STACKCHAN_AUTONOMY_CHATTER_MIN_S", label: "自分から話す間隔・最短（秒）", kind: "number", placeholder: "300", hint: "0 にすると自分からは話しません。" },
      { key: "STACKCHAN_AUTONOMY_CHATTER_MAX_S", label: "自分から話す間隔・最長（秒）", kind: "number", placeholder: "900" },
      { key: "STACKCHAN_AUTONOMY_ABSENT_S", label: "あいさつする不在時間（秒）", kind: "number", placeholder: "60", hint: "これより長く誰も見えなかったあとに来た顔にあいさつします。" },
      { key: "STACKCHAN_AUTONOMY_GREET_COOLDOWN_S", label: "あいさつの最短間隔（秒）", kind: "number", placeholder: "300" },
    ],
  },
  {
    id: "music",
    title: "音楽（YouTube Music / Pear Desktop）",
    lead: "Pear Desktop の API Server を通して、PC で YouTube Music を流します。音声モードでは、話しかけている間だけ音楽を下げます。",
    vars: [
      { key: "STACKCHAN_MUSIC_URL", label: "Pear Desktop API Server の URL", placeholder: "http://127.0.0.1:26538" },
      { key: "STACKCHAN_MUSIC_CLIENT_ID", label: "許可を求めるクライアント ID", placeholder: "stackchan-mcp" },
      { key: "STACKCHAN_MUSIC_TOKEN_FILE", label: "トークンの保存先", placeholder: "~/.stackchan/pear-desktop-token.json" },
      {
        key: "STACKCHAN_MUSIC_DUCK",
        label: "話しかけている間は音楽を下げる",
        kind: "select",
        options: [
          { value: "", label: "下げる" },
          { value: "off", label: "下げない" },
        ],
      },
      { key: "STACKCHAN_MUSIC_DUCK_LEVEL", label: "下げている間の音量スライダー（0〜100）", kind: "number", placeholder: "30" },
      { key: "STACKCHAN_MUSIC_DUCK_RELEASE_S", label: "話し終えてから戻すまで（秒）", kind: "number", placeholder: "1.5" },
      { key: "STACKCHAN_MUSIC_DUCK_REPLY_WAIT_S", label: "返事がないとき下げておく最長（秒）", kind: "number", placeholder: "20" },
    ],
  },
  {
    id: "hooks",
    title: "通知とフック",
    vars: [
      { key: "STACKCHAN_AUDIO_HOOK_URL", label: "音声フック URL", hint: "機体側から始まった聞き取りの音声を Ogg/Opus で POST します。" },
      { key: "STACKCHAN_AUDIO_HOOK_TOKEN", label: "音声フックのトークン", kind: "secret" },
      { key: "STACKCHAN_NOTIFY_CONFIG", label: "通知設定 YAML のパス" },
    ],
  },
];

export const KNOWN_KEYS = new Set(ENV_GROUPS.flatMap((g) => g.vars.map((v) => v.key)));

export const EXTRAS = [
  { id: "tts", label: "音声合成の基本（VOICEVOX）" },
  { id: "tts-irodori", label: "音声合成: Irodori" },
  { id: "tts-elevenlabs", label: "音声合成: ElevenLabs" },
  { id: "tts-fish-audio", label: "音声合成: Fish Audio" },
  { id: "tts-speaker", label: "PC のスピーカーで話す（miniaudio）" },
  { id: "stt-faster-whisper", label: "音声認識: faster-whisper（ローカル）" },
  { id: "stt-faster-whisper-cuda", label: "音声認識: faster-whisper（ローカル・GPU）" },
  { id: "stt-openai", label: "音声認識: OpenAI" },
  { id: "face-follow", label: "顔追従（onnxruntime）" },
  { id: "face-follow-cuda", label: "顔追従（NVIDIA GPU・onnxruntime-gpu）" },
];

export function generateToken(): string {
  const bytes = new Uint8Array(24);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Values of variables with these words in their name are entered masked. */
export function isSecretName(name: string): boolean {
  return /TOKEN|KEY|SECRET|PASSWORD|PASS/i.test(name);
}
