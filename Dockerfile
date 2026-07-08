FROM python:3-alpine

# Dependencies:
# - enocean lib from mak-gitdev fork, pinned to the commit running in production
# - paho-mqtt 2.1.0 (code uses the v1 callback API, which paho 2.x still supports)
# - pyyaml/tinydb are required by the Home Assistant overlay
RUN apk add --no-cache git && \
    python3 -m pip install --upgrade pip setuptools wheel && \
    pip3 install pyyaml==6.0.1 tinydb==4.7.1 paho-mqtt==2.1.0 && \
    pip3 install git+https://github.com/mak-gitdev/enocean.git@7956cce9365ae13dc057ba8bb09e2934fe5a1b2f

WORKDIR /app
COPY . /app/enocean-mqtt
RUN cd /app/enocean-mqtt && pip3 install -e .

VOLUME /config

ENTRYPOINT ["python", "/usr/local/bin/enoceanmqtt", "/config/enoceanmqtt.conf"]
