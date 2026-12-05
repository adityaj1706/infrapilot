/** Ports of the e2e stack. Not the dev ones (API 8000, web 5173), so a running dev
 * setup is never reused or disturbed. */
export const API_PORT = 8001;
export const WEB_PORT = 5174;
export const WEB_ORIGIN = `http://localhost:${WEB_PORT}`;
export const API_BASE = `http://127.0.0.1:${API_PORT}/api`;
