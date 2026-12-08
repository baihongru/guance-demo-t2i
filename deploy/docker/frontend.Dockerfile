ARG NODE_IMAGE
ARG NGINX_IMAGE
FROM ${NODE_IMAGE} AS build
WORKDIR /src
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build
FROM ${NGINX_IMAGE}
COPY --from=build /src/dist /usr/share/nginx/html
COPY deploy/docker/nginx.conf.template /etc/nginx/t2i.conf.template
COPY --chmod=755 deploy/docker/frontend-entrypoint.sh /entrypoint.sh
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/entrypoint.sh"]
