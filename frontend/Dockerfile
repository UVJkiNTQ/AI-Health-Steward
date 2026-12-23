# Stage 1: build production assets on Node 22 (matches pdfjs-dist>=6 engine requirement)
FROM node:22-alpine AS builder

WORKDIR /app

COPY package.json package-lock.json* ./
RUN npm ci

COPY . .
RUN npm run build

# Stage 2: serve static SPA & reverse-proxy /api to backend via Nginx
FROM nginxinc/nginx-unprivileged:stable-alpine

USER root
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist /usr/share/nginx/html
RUN chmod 644 /etc/nginx/conf.d/default.conf && chmod -R a+rX /usr/share/nginx/html
USER 101

EXPOSE 5173

CMD ["nginx", "-g", "daemon off;"]
