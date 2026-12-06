const INFOMANIAK_HOST = 'api.infomaniak.com';
const PRODUCT_ID_PATTERN = /^[1-9]\d*$/;

function isInfomaniakHost(baseUrl) {
  try {
    return new URL(baseUrl).hostname === INFOMANIAK_HOST;
  } catch {
    return false;
  }
}

function getInfomaniakProductId(baseUrl) {
  try {
    const url = new URL(baseUrl);
    if (url.hostname !== INFOMANIAK_HOST) return '';
    return url.pathname.match(/^\/2\/ai\/([1-9]\d*)\/openai\/?$/)?.[1] || '';
  } catch {
    return '';
  }
}

function buildInfomaniakBaseUrl(productId) {
  const normalized = String(productId || '').trim();
  if (!PRODUCT_ID_PATTERN.test(normalized)) return '';
  return `https://${INFOMANIAK_HOST}/2/ai/${normalized}/openai`;
}

module.exports = {
  buildInfomaniakBaseUrl,
  getInfomaniakProductId,
  isInfomaniakHost,
  PRODUCT_ID_PATTERN,
};
