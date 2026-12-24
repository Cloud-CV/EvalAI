FROM nginx:1.30.8-alpine
COPY private_staging/docker/nginx.conf /etc/nginx/nginx.conf
COPY private_staging/docker/proxy.conf /etc/nginx/conf.d/default.conf
COPY private_staging/docker/index.html private_staging/docker/access.js private_staging/docker/access.css /code/private/
USER nginx
ENTRYPOINT ["nginx", "-g", "daemon off;"]
