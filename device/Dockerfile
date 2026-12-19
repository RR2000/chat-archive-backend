# chat-archive device: the WhatsApp linked device (Baileys pinned in package-lock.json). No published port: it calls
# the backend's internal ingest; port 8090 (media on demand) is reachable only on the stack's overlay.
# Volume /data: auth state of the session (keep it private: whoever has it reads the account) and the spool.
FROM node:22.24.0-trixie-slim
ENV NODE_ENV=production
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-fund --no-audit && npm cache clean --force
COPY index.mjs ./
RUN mkdir -p /data /run/pairing && chown 10001:10001 /data /run/pairing
USER 10001
EXPOSE 8090
HEALTHCHECK --interval=60s --timeout=5s --start-period=60s \
  CMD node -e "fetch('http://127.0.0.1:8090/health',{headers:{authorization:'Bearer '+process.env.CA_INGEST_TOKEN}}).then(r=>process.exit(r.status===200?0:1)).catch(()=>process.exit(1))"
CMD ["node", "index.mjs"]
