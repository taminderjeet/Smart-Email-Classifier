// src/services/api.js
// Centralized axios wrapper and API helpers for backend calls.
// Uses REACT_APP_API_URL as the base and authenticates cross-origin via Bearer tokens.

import axios from 'axios';

// Keep credentials enabled for CORS compatibility when ALLOWED_ORIGINS is explicit
axios.defaults.withCredentials = true;

// Normalize base URL (strip trailing slash) and provide sensible default for local dev
const API_BASE = (process.env.REACT_APP_API_URL || 'http://localhost:8000').replace(/\/+$/, '');

// Axios instance
const api = axios.create({
  baseURL: API_BASE,
  withCredentials: true,
  headers: {
    'Content-Type': 'application/json',
  },
  // Increased timeout for Gmail fetch + classification (2 minutes)
  timeout: 120000,
});

export const AUTH_UPDATED_EVENT = 'mailxpert:auth-updated';

// Module-level deduplication maps so React 18 StrictMode double-execution
// never sends the single-use ?auth_code= twice.
const exchangePromises = new Map();
const appliedExchangeResults = new Map();

// Utility to read gmail token from localStorage
export function getAuthToken() {
  try {
    return localStorage.getItem('gmailToken');
  } catch {
    return null;
  }
}

function authHeaders(token) {
  return token ? { Authorization: `Bearer ${token}` } : undefined;
}

export function clearStoredAuth({ clearEmailCache = false } = {}) {
  try {
    if (clearEmailCache) {
      localStorage.clear();
    } else {
      localStorage.removeItem('gmailToken');
      localStorage.removeItem('userEmail');
      localStorage.removeItem('currentUserEmail');
      localStorage.removeItem('userName');
      localStorage.removeItem('userPicture');
    }
  } catch {}
  try {
    window.dispatchEvent(new Event(AUTH_UPDATED_EVENT));
  } catch {}
}

export function applyAuthSession(data, authCode = null) {
  if (authCode && appliedExchangeResults.has(authCode)) {
    return appliedExchangeResults.get(authCode);
  }
  const accessToken = data?.access_token;
  const user = data?.user || {};
  const userEmail = (user.email || '').trim().toLowerCase();
  if (!accessToken || !userEmail) {
    throw new Error('Invalid authentication session payload');
  }

  let accountSwitched = false;
  try {
    const prevEmail = (
      localStorage.getItem('currentUserEmail') ||
      localStorage.getItem('userEmail') ||
      ''
    ).trim().toLowerCase();
    accountSwitched = Boolean(prevEmail && prevEmail !== userEmail);
    if (accountSwitched) {
      localStorage.clear();
    }
    localStorage.setItem('gmailToken', accessToken);
    localStorage.setItem('userEmail', userEmail);
    localStorage.setItem('currentUserEmail', userEmail);
    if (user.name) localStorage.setItem('userName', user.name);
    else localStorage.removeItem('userName');
    if (user.picture) localStorage.setItem('userPicture', user.picture);
    else localStorage.removeItem('userPicture');
  } catch {}

  const result = {
    access_token: accessToken,
    user: {
      email: userEmail,
      name: user.name || '',
      picture: user.picture || '',
    },
    accountSwitched,
  };
  if (authCode) {
    appliedExchangeResults.set(authCode, result);
  }
  try {
    window.dispatchEvent(new Event(AUTH_UPDATED_EVENT));
  } catch {}
  return result;
}

export async function exchangeAuthCode(code) {
  const trimmed = typeof code === 'string' ? code.trim() : '';
  if (!trimmed) {
    throw new Error('Missing authorization code');
  }
  if (exchangePromises.has(trimmed)) {
    return exchangePromises.get(trimmed);
  }
  const promise = (async () => {
    const res = await api.post('/auth/exchange', { code: trimmed });
    const data = res?.data;
    if (!data || !data.access_token || !data.user?.email) {
      throw new Error('Invalid authorization exchange response');
    }
    return applyAuthSession(data, trimmed);
  })();
  exchangePromises.set(trimmed, promise);
  return promise;
}

// Auth
export async function getAuthStatus() {
  const token = getAuthToken();
  if (!token) {
    return { loggedIn: false, logged_in: false };
  }
  try {
    const res = await api.get('/auth/status', { headers: authHeaders(token) });
    return res.data;
  } catch (err) {
    if (err?.response?.status === 401) {
      clearStoredAuth();
      return { loggedIn: false, logged_in: false };
    }
    throw err;
  }
}

// For login, callers should navigate the browser to this URL (redirects to Google OAuth)
export function startAuthLogin() {
  return `${API_BASE}/auth/login`;
}

export async function logout() {
  const token = getAuthToken();
  try {
    const res = await api.post('/auth/logout', null, { headers: authHeaders(token) });
    return res.data;
  } catch {
    return { ok: true };
  }
}

// Clear user data on backend (processed IDs and emails) when logging out or switching accounts
export async function clearUserData() {
  const token = getAuthToken();
  if (!token) {
    return { success: false };
  }
  try {
    const res = await api.post('/clear-user-data', null, { headers: authHeaders(token) });
    return res.data;
  } catch (err) {
    if (err?.response?.status === 401) {
      clearStoredAuth();
    }
    return { success: false };
  }
}

// Gmail/email actions
export async function fetchEmails() {
  const token = getAuthToken();
  if (!token) {
    throw new Error('Missing Gmail token. Please connect Gmail.');
  }
  try {
    const res = await api.post('/fetch-emails', null, { headers: authHeaders(token) });
    return res.data;
  } catch (err) {
    if (err?.response?.status === 401) {
      clearStoredAuth();
      throw new Error('Unauthorized. Please reconnect Gmail.');
    }
    throw err;
  }
}

export async function getAllProcessedEmails() {
  const token = getAuthToken();
  if (!token) {
    throw new Error('Missing Gmail token. Please connect Gmail.');
  }
  try {
    const res = await api.get('/emails', { headers: authHeaders(token) });
    return res.data;
  } catch (err) {
    if (err?.response?.status === 401) {
      clearStoredAuth();
      throw new Error('Unauthorized. Please reconnect Gmail.');
    }
    throw err;
  }
}

// Fetch recent Gmail messages and classify only new ones on the backend
export async function fetchAndClassify(options = {}) {
  const { max_results = 15, q } = options || {}; // Reduced default to 15 for faster processing
  const token = getAuthToken();
  if (!token) {
    throw new Error('Missing Gmail token. Please connect Gmail.');
  }

  const headers = authHeaders(token);
  const params = new URLSearchParams();
  if (q) params.set('q', q);
  params.set('max_results', String(max_results));
  const url = `/fetch-and-classify?${params.toString()}`;

  try {
    const res = await api.post(url, null, {
      headers,
      timeout: 300000, // 5 minutes for this specific request
    });
    return res.data; // { new_count, processed: [...] }
  } catch (err) {
    const status = err?.response?.status;
    if (status === 401) {
      clearStoredAuth();
      throw new Error('Unauthorized. Please reconnect Gmail.');
    }
    const msg = err?.response?.data?.detail || err?.message || 'Request failed';
    throw new Error(`Failed to fetch and classify: ${msg}`);
  }
}

// Classification: send one email to /predict and get top-2 categories
export async function predictEmail(subject, body) {
  const res = await api.post('/predict', { subject, body });
  // Expect an array of labels
  return Array.isArray(res.data) ? res.data : ['General', 'Information'];
}

// Useful exports for advanced consumers
export { api, API_BASE };

const apiExports = {
  getAuthStatus,
  getAuthToken,
  startAuthLogin,
  exchangeAuthCode,
  applyAuthSession,
  clearStoredAuth,
  fetchEmails,
  getAllProcessedEmails,
  fetchAndClassify,
  logout,
  clearUserData,
  predictEmail,
  api,
  API_BASE,
  AUTH_UPDATED_EVENT,
};

export default apiExports;
