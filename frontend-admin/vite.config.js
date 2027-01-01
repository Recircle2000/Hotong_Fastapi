import react from "@vitejs/plugin-react-swc";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig, loadEnv } from "vite";
export default defineConfig(({ mode }) => {
    // 로컬 도커에서는 ADMIN_API_PROXY_TARGET=http://api:8000 으로 api 컨테이너를 본다.
    const apiTarget = loadEnv(mode, process.cwd(), "").ADMIN_API_PROXY_TARGET || "http://127.0.0.1:8000";
    const proxy = { target: apiTarget, changeOrigin: true };
    return {
        base: "/admin-v2/",
        plugins: [react(), tailwindcss()],
        server: {
            host: "0.0.0.0",
            port: 5173,
            proxy: {
                "/api": proxy,
                "/auth": proxy,
                "/shuttle": proxy,
                "/version": proxy,
                "/health": proxy
            }
        }
    };
});
