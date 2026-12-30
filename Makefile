PREFIX      ?= $(HOME)/stream-frame
UPSTREAM    ?= http://127.0.0.1:8101
CC          ?= cc
CFLAGS      ?= -O2 -fPIC -Wall -Wextra -shared
VULKAN_INC  ?= /usr/include
PY          ?= python3

LAYER_SRC   := layer/vrcap.c
LAYER_OUT   := build/libvrcap.so
MANIFEST    := layer/vrcap_layer.json

# the hardware encoder helper: Linux only, optional, and quick only with the CPU's dot product
SFENC_ARCH  ?= $(if $(filter aarch64,$(shell uname -m)),-march=armv8.2-a+dotprod,)

.PHONY: all layer layer-test sfenc sfpose sfcode steady-test test lint run install install-layer install-units clean

all: layer

# ---------------------------------------------------------------- layer
layer: $(LAYER_OUT)

$(LAYER_OUT): $(LAYER_SRC)
	@test -f "$(VULKAN_INC)/vulkan/vulkan.h" || { \
	  echo "vulkan headers not found in $(VULKAN_INC)"; \
	  echo "hint: git clone --depth 1 https://github.com/KhronosGroup/Vulkan-Headers /tmp/vkh"; \
	  echo "      make layer VULKAN_INC=/tmp/vkh/include"; exit 1; }
	@mkdir -p build
	$(CC) $(CFLAGS) -I$(VULKAN_INC) -o $@ $< -ldl -lm -lpthread
	@echo "built $@"

# a process that presents to nothing, for tests/test_layer.py
layer-test: build/test_present

build/test_present: layer/test_present.c
	@mkdir -p build
	$(CC) -O2 -Wall -Wextra -I$(VULKAN_INC) -o $@ $< -lvulkan

sfenc: build/sfenc

build/sfenc: native/sfenc.c native/steady.h native/sfpose.h
	@mkdir -p build
	$(CC) -O3 -Wall -Wextra $(SFENC_ARCH) -o $@ $< -lm -lpthread
	@echo "built $@"

# tells sfenc where the headset looks; finds OpenVR at run time, so it builds anywhere
sfpose: build/sfpose

build/sfpose: native/sfpose.c native/sfpose.h native/openvr_min.h
	@mkdir -p build
	$(CC) -O2 -Wall -Wextra -o $@ $< -lm -ldl
	@echo "built $@"

# shows a pairing code in the headset
sfcode: build/sfcode

build/sfcode: native/sfcode.c native/openvr_min.h
	@mkdir -p build
	$(CC) -O2 -Wall -Wextra -o $@ $< -ldl
	@echo "built $@"

steady-test: build/test_steady

build/test_steady: native/test_steady.c native/steady.h native/sfpose.h
	@mkdir -p build
	$(CC) -O2 -Wall -Wextra -o $@ $< -lm

# Vulkan headers missing? SteamOS and most distros ship them; otherwise:
#   git clone --depth 1 https://github.com/KhronosGroup/Vulkan-Headers /tmp/vkh
#   make layer VULKAN_INC=/tmp/vkh/include
$(LAYER_SRC): ;

# ---------------------------------------------------------------- dev
run:
	$(PY) server/streamframe.py -v

dev:                      # page from this checkout, picture and /status from UPSTREAM
	$(PY) scripts/devserver.py --upstream $(UPSTREAM)

test:
	$(PY) -m pytest -q tests

lint:
	$(PY) -m ruff check server tests
	$(PY) -m py_compile server/streamframe.py server/settings.py server/gaze.py server/hotspot.py server/clip.py server/network.py server/quality.py server/view.py server/capture_request.py server/rtsp_push.py

# ---------------------------------------------------------------- install
install: install-layer install-units
	@echo "done — enable with: systemctl --user enable --now streamframe.service"

install-layer: layer
	install -d $(PREFIX)/layer $(PREFIX)/bin
	install -m 755 $(LAYER_OUT) $(PREFIX)/layer/libvrcap.so
	install -m 644 $(MANIFEST) $(PREFIX)/layer/vrcap_layer.json
	@echo "layer installed to $(PREFIX)/layer — see docs/install.md to register it"

install-units: $(if $(filter Linux,$(shell uname -s)),sfenc sfpose sfcode,)
	install -d $(PREFIX)/bin $(PREFIX)/config $(PREFIX)/server/web $(PREFIX)/systemd
	for tool in sfenc sfpose sfcode; do if [ -f build/$$tool ]; then install -m 755 build/$$tool $(PREFIX)/bin/$$tool; fi; done
	install -m 755 server/streamframe.py $(PREFIX)/server/streamframe.py
	install -m 644 server/settings.py $(PREFIX)/server/settings.py
	install -m 644 server/gaze.py $(PREFIX)/server/gaze.py
	install -m 644 server/hotspot.py $(PREFIX)/server/hotspot.py
	install -m 644 server/clip.py $(PREFIX)/server/clip.py
	install -m 644 server/network.py $(PREFIX)/server/network.py
	install -m 644 server/quality.py $(PREFIX)/server/quality.py
	install -m 644 server/view.py $(PREFIX)/server/view.py
	install -m 644 server/headpose.py $(PREFIX)/server/headpose.py
	install -m 644 server/pairing.py $(PREFIX)/server/pairing.py
	install -m 644 server/rest.py $(PREFIX)/server/rest.py
	install -m 644 server/capture_request.py $(PREFIX)/server/capture_request.py
	install -m 644 server/rtsp_push.py $(PREFIX)/server/rtsp_push.py
	install -m 644 server/vrstreamd.py $(PREFIX)/server/vrstreamd.py   # alias for existing units
	install -m 644 server/web/index.html $(PREFIX)/server/web/index.html
	install -m 644 server/web/qr.js $(PREFIX)/server/web/qr.js
	install -m 644 server/web/favicon.ico server/web/icon.svg server/web/apple-touch-icon.png $(PREFIX)/server/web/
	install -m 644 config/mediamtx.yml $(PREFIX)/config/mediamtx.yml
	install -m 644 systemd/streamframe.service $(PREFIX)/systemd/
	install -m 644 systemd/mediamtx.service $(PREFIX)/systemd/
	install -d $(HOME)/.config/systemd/user
	install -m 644 systemd/streamframe.service $(HOME)/.config/systemd/user/
	install -m 644 systemd/mediamtx.service $(HOME)/.config/systemd/user/
	systemctl --user daemon-reload
	@echo "units installed — download mediamtx into $(PREFIX)/bin first (scripts/install.sh does it)"

clean:
	rm -rf build
