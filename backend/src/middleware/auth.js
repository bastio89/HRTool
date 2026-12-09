const jwt = require('jsonwebtoken');
const { JWT_SECRET } = require('../routes/auth');
const db = require('../database');

// Routes that don't require authentication
const PUBLIC_PATHS = [
  '/api/auth/login',
  '/api/auth/token-login',
  '/api/health',
  '/api/docs',
  '/api/docs.json',
  '/api/matching/external',
  // Fremdsysteme authentifizieren sich dort per API-Key (siehe routes/exports.js).
  '/api/exports/external',
];

function isPublicPath(path) {
  if (path === '/api/docs' || path.startsWith('/api/docs/') || path === '/api/docs.json') {
    // Die vollstaendige API-Dokumentation gehoert nicht ins oeffentliche Netz.
    return process.env.NODE_ENV !== 'production';
  }
  return PUBLIC_PATHS.some(p => path === p || path.startsWith(p + '/'));
}

// Bilder und Downloads werden vom Browser ueber <img src> bzw. einen Link
// geladen - dort laesst sich kein Authorization-Header setzen. Nur diese
// lesenden Routen akzeptieren das Token deshalb aus der Query. Ueberall sonst
// waere es ein unnoetiges Leck: Query-Parameter landen in Zugriffsprotokollen,
// im Browserverlauf und im Referer-Header.
const QUERY_TOKEN_PATTERNS = [
  /^\/api\/uploads\/download\/[^/]+$/,
  /^\/api\/uploads\/preview\/[^/]+$/,
  /^\/api\/candidate-details\/[^/]+\/photo$/,
];

function allowsQueryToken(path) {
  return QUERY_TOKEN_PATTERNS.some(re => re.test(path));
}

function authMiddleware(req, res, next) {
  // Public routes and CORS preflight don't need auth
  if (req.method === 'OPTIONS' || isPublicPath(req.path)) {
    return next();
  }

  const authHeader = req.headers.authorization;
  const queryToken = allowsQueryToken(req.path) ? req.query?.token : undefined;
  const tokenStr = authHeader?.startsWith('Bearer ') ? authHeader.split(' ')[1] : queryToken;
  
  if (!tokenStr) {
    return res.status(401).json({ error: 'Authentifizierung erforderlich' });
  }

  let decoded;
  try {
    decoded = jwt.verify(tokenStr, JWT_SECRET);
  } catch (err) {
    return res.status(401).json({ error: 'Token ungültig oder abgelaufen' });
  }
  if (decoded.login_token_hash) {
    try {
      const user = db.prepare(
        'SELECT id, username, display_name, role FROM users WHERE id = ? AND login_token_hash = ?'
      ).get(decoded.id, decoded.login_token_hash);
      if (!user) return res.status(401).json({ error: 'Login-Token ungültig oder widerrufen' });
      req.user = user;
    } catch (error) {
      console.error('Login token validation error:', error);
      return res.status(500).json({ error: 'Fehler beim Prüfen des Login-Tokens' });
    }
  } else {
    req.user = decoded;
  }
  next();
}

module.exports = authMiddleware;
