FROM node:24-alpine

WORKDIR /app
COPY --chown=node:node app/server.mjs ./server.mjs
USER node
ENV NODE_ENV=production
EXPOSE 8080
CMD ["node", "server.mjs"]
