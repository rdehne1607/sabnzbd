# Build with docker build -f homelab-scim/Dockerfile homelab-scim
FROM alpine:3.23 AS cpp
RUN apk add --no-cache g++ curl bash ca-certificates
WORKDIR /src
COPY compile.sh model.cpp listener.cpp test.cpp ./
RUN bash compile.sh /out
FROM ghcr.io/rdehne1607/sabnzbd@sha256:4e8861f4220cf41ce8045203bd79dd6f9873788553cf7111619c4d932b63bb4b
COPY --from=cpp /out/directory.so /opt/scim/directory.so
COPY sitecustomize.py /opt/scim/sitecustomize.py
ENV PYTHONPATH=/opt/scim
