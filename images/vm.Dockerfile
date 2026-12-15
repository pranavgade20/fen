# macOS only: helpers run inside Docker Desktop's Linux VM, which owns the
# container bridges and the only Unix sockets that agent containers can reach.
FROM python:3.13-alpine
RUN apk add --no-cache nftables openssh-client-common
COPY socket_relay.py /app/socket_relay.py
ENTRYPOINT []
