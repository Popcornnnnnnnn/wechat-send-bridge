CC ?= clang
CFLAGS ?= -O2 -Wall
FRAMEWORKS = -framework Foundation -framework AppKit \
             -framework ApplicationServices -framework CoreGraphics

wxsend: src/wxsend.m
	$(CC) $(CFLAGS) $(FRAMEWORKS) -o wxsend src/wxsend.m

clean:
	rm -f wxsend

.PHONY: clean
