CC ?= clang
CFLAGS ?= -O2 -Wall -Wextra -Werror=implicit-function-declaration
FRAMEWORKS = -framework Foundation -framework AppKit \
             -framework ApplicationServices -framework CoreGraphics \
             -framework ImageIO -framework Vision

wxsend: src/wxsend.m
	$(CC) $(CFLAGS) -fobjc-arc $(FRAMEWORKS) -o wxsend src/wxsend.m

test:
	PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py" -v

sanitize:
	@if grep -rnE 'wxid_[a-z0-9]{8,}|[A-Z0-9]{10}\.com|/Users/[a-zA-Z]+/|sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|Bearer [A-Za-z0-9._-]{16,}' \
	  . --exclude-dir=.git --exclude-dir=__pycache__ --exclude=.git --exclude=wxsend; then \
	  echo "SANITIZATION FAILED: sensitive pattern matched"; exit 1; \
	fi
	@if git ls-files | grep -Ei '\.(app|dylib|p12|pem|key|mobileprovision|provisionprofile)$$|^version_bin/'; then \
	  echo "SANITIZATION FAILED: prohibited tracked file"; exit 1; \
	fi
	@echo "SANITIZE OK"

clean:
	rm -f wxsend

.PHONY: clean test sanitize
