CC ?= cc
CFLAGS ?= -O2 -Wall -Wextra -Werror -std=c11
LDLIBS ?= -ljson-c -lsystemd -lcrypto -ltss2-sys -ltss2-tctildr
DESTDIR ?=
PREFIX ?= /usr

all: mjolnir-fleet

mjolnir-fleet: fleet.c attest.c attest.h attest-tpm.c
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ fleet.c attest.c attest-tpm.c $(LDFLAGS) $(LDLIBS)

install: mjolnir-fleet
	install -Dm755 mjolnir-fleet "$(DESTDIR)$(PREFIX)/bin/mjolnir-fleet"

clean:
	rm -f mjolnir-fleet

.PHONY: all install clean
