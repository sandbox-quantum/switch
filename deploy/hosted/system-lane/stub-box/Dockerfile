# The system lane's box image: what the box operator's template runs, cut down to what Core sees of a box. The
# template gives each container its own command (the starter `sh -c`, the agents container `/usr/bin/tini ...`) and
# the controller container the image's entrypoint, all as non-root users on a read-only root, so this image has a
# shell, a `/usr/bin/tini` that only waits, and a controller that enrols with its code and reports an idle box.
FROM python:3.13-alpine@sha256:9ef1a599f863231c3d91e941389bfdc4a2d6070557243d54df1a4e57015b960e

COPY stub_controller.py /stub/stub_controller.py
COPY tini /usr/bin/tini
RUN chmod 0555 /usr/bin/tini /stub/stub_controller.py

ENTRYPOINT ["python3", "-u", "/stub/stub_controller.py"]
