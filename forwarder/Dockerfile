# forwarder/Dockerfile -- build from the REPO ROOT so sources/_lanes.py is in
# the build context:
#
#   docker build -f forwarder/Dockerfile -t mb-forwarder .
FROM python:3.14-slim

WORKDIR /app
RUN pip install --no-cache-dir requests

# Only the two things the forwarder needs. sources/__init__.py is standalone --
# stdlib plus requests and urllib3, no db/settings/main and no sibling source
# modules -- so this does NOT drag Seekr into the image.
COPY sources/__init__.py sources/_lanes.py /app/sources/
COPY forwarder/ /app/forwarder/

ENV PYTHONUNBUFFERED=1
EXPOSE 5001
CMD ["python", "-m", "forwarder.app"]
