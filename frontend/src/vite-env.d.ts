/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** Base URL of the API including /api, e.g. http://127.0.0.1:8000/api */
  readonly VITE_API_BASE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
