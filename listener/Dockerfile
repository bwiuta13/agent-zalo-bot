FROM oven/bun:1.2-slim
WORKDIR /app
COPY package.json ./
RUN bun install --production
COPY index.ts ./
# User "bun" (UID 1000) trùng UID user trên VM để ghi được ./data/zca
USER bun
CMD ["bun", "index.ts"]
