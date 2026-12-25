FROM node:22-alpine
WORKDIR /app
COPY package*.json ./
RUN npm ci --omit=dev
COPY .next/ .next/
COPY public/ public/
COPY next.config.* ./
USER node
CMD ["npm", "start"]
