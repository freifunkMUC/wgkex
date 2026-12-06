FROM gcr.io/bazel-public/bazel:9.3.3@sha256:5150663489eabb308d0a6510ad826d1183fd55020d0425510e219bf308c50545 AS builder
# Make sure .bazelversion and the version of image are identical

WORKDIR /wgkex

COPY .bazelrc BUILD MODULE.bazel MODULE.bazel.lock requirements_lock.txt ./
COPY wgkex ./wgkex

RUN ["bazel", "build", "//wgkex/broker:app"]
RUN ["bazel", "build", "//wgkex/worker:app"]
RUN ["cp", "-rL", "bazel-bin", "bazel"]
# pip/setuptools of the bundled interpreter are not needed at runtime
RUN rm -rf bazel/wgkex/*/app.runfiles/rules_python++python+python_3_*/lib/python3.*/site-packages/pip* \
           bazel/wgkex/*/app.runfiles/rules_python++python+python_3_*/lib/python3.*/site-packages/setuptools*


FROM debian:13-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
WORKDIR /wgkex

COPY --from=builder /wgkex/bazel /wgkex/
# Compose healthchecks run "python3": link the bundled interpreter (Debian slim has none)
RUN set -e; py=$(echo /wgkex/wgkex/broker/app.runfiles/rules_python++python+python_3_*/bin/python3); \
    test -x "$py"; ln -s "$py" /usr/local/bin/python3; python3 -c 'import socket, ssl'

COPY entrypoint /entrypoint

EXPOSE 5000

ENTRYPOINT ["/entrypoint"]
CMD ["broker"]
