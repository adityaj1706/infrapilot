import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter, Link, Route, Routes } from "react-router";
import { ApiError } from "./api/client";
import "./index.css";
import { HomePage } from "./pages/HomePage";
import { RunPage } from "./pages/RunPage";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      // A 4xx will not change on retry (e.g. 404 run); network errors and 5xx get one retry.
      retry: (count, error) => !(error instanceof ApiError && error.status >= 400 && error.status < 500) && count < 1,
    },
  },
});

function App() {
  return (
    <div className="mx-auto max-w-7xl p-4">
      <header className="mb-4 flex items-center gap-4 border-b border-slate-200 pb-3">
        <Link to="/" className="font-semibold">InfraPilot</Link>
        <span className="text-xs text-slate-500">prompt → validated Terraform</span>
      </header>
      <Routes>
        <Route path="/" element={<HomePage />} />
        <Route path="/runs/:id" element={<RunPage />} />
        <Route path="*" element={<p className="text-sm">Page not found. <Link className="underline" to="/">Home</Link></p>} />
      </Routes>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <App />
      </BrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
);
