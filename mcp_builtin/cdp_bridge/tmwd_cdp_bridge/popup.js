const DEFAULT_CONFIG = {
  bridgeUrl: 'ws://127.0.0.1:18765',
  bridgeToken: '__default__',
  bridgeEnabled: true,
};

const WS_RE = /^wss?:\/\/.+/i;

document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('saveBridge').addEventListener('click', saveBridgeConfig);
  document.getElementById('genToken').addEventListener('click', generateToken);
  document.getElementById('bridgeUrl').addEventListener('input', updatePreview);
  document.getElementById('bridgeEnabled').addEventListener('change', updatePreview);
  loadBridgeConfig();
});

async function loadBridgeConfig() {
  const resp = await chrome.runtime.sendMessage({ cmd: 'bridge_config_get' });
  const config = resp?.data || DEFAULT_CONFIG;
  document.getElementById('bridgeUrl').value = config.bridgeUrl || DEFAULT_CONFIG.bridgeUrl;
  document.getElementById('bridgeToken').value = config.bridgeToken || '';
  document.getElementById('bridgeEnabled').checked = config.bridgeEnabled !== false;
  updatePreview();
}

function readBridgeConfig() {
  const rawUrl = document.getElementById('bridgeUrl').value.trim();
  const bridgeToken = document.getElementById('bridgeToken').value.trim();
  const bridgeEnabled = document.getElementById('bridgeEnabled').checked;
  // 允许省略 ws:// 前缀，自动补齐。
  let bridgeUrl = rawUrl || DEFAULT_CONFIG.bridgeUrl;
  if (!/^wss?:\/\//i.test(bridgeUrl)) bridgeUrl = 'ws://' + bridgeUrl;
  return { bridgeUrl, bridgeToken, bridgeEnabled };
}

function updatePreview() {
  const state = document.getElementById('state');
  const cfg = readBridgeConfig();
  const urlEl = document.getElementById('bridgeUrl');
  const urlValid = WS_RE.test(cfg.bridgeUrl);
  if (!urlValid) {
    urlEl.style.borderColor = '#ef4444';
    document.getElementById('wsPreview').textContent = cfg.bridgeEnabled
      ? '⚠️ 地址需以 ws:// 或 wss:// 开头'
      : '已关闭连接（开关未开启）';
  } else {
    urlEl.style.borderColor = '';
    document.getElementById('wsPreview').textContent = cfg.bridgeEnabled
      ? cfg.bridgeUrl
      : '已关闭连接（开关未开启）';
  }
  if (state) state.textContent = '';
}

async function saveBridgeConfig() {
  const state = document.getElementById('state');
  const config = readBridgeConfig();
  if (config.bridgeEnabled && !WS_RE.test(config.bridgeUrl)) {
    document.getElementById('wsPreview').textContent = '⚠️ 地址需以 ws:// 或 wss:// 开头，不能保存';
    return;
  }
  const resp = await chrome.runtime.sendMessage({ cmd: 'bridge_config_set', config });
  if (resp?.data?.bridgeToken) {
    document.getElementById('bridgeToken').value = resp.data.bridgeToken;
  }
  if (state) state.textContent = config.bridgeEnabled ? 'Bridge 连接已保存并重连' : 'Bridge 连接已断开';
  updatePreview();
}

function generateToken() {
  const arr = new Uint8Array(12);
  crypto.getRandomValues(arr);
  const token = Array.from(arr, b => b.toString(16).padStart(2, '0')).join('');
  document.getElementById('bridgeToken').value = token;
}
