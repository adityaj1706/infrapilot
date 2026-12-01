import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  // localhost:5173 is one of the two origins the API's CORS allows. No proxy:
  // the browser calls the API directly, so CORS is exercised in development.
  server: { host: "localhost", port: 5173, strictPort: true },
  test: { environment: "node", include: ["src/**/*.test.ts"] },
});
