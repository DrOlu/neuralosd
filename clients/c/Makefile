# clients/c — libnosd (the sqlite-style C client for neuralOSd)
#
#   make            build libnosd.a and the smoke binary
#   make example    build the example
#   make test       build and run the smoke binary (needs a server; the
#                   pytest in tests/test_c_client.py starts one for you)
#   make clean

CC ?= cc
CFLAGS ?= -O2 -Wall -Wextra -Wpedantic -std=c11
PREFIX ?= /usr/local

all: libnosd.a nosd_smoke

nosd.o: nosd.c nosd.h
	$(CC) $(CFLAGS) -I. -c nosd.c -o $@

libnosd.a: nosd.o
	ar rcs $@ $^

nosd_smoke: nosd_smoke.c nosd.o nosd.h
	$(CC) $(CFLAGS) -I. nosd_smoke.c nosd.o -o $@

example: example.c nosd.o nosd.h
	$(CC) $(CFLAGS) -I. example.c nosd.o -o $@

test: nosd_smoke
	./nosd_smoke unix:/tmp/nosd-e2e.sock "$${NOSD_TOKEN:-testtoken}"

install: libnosd.a nosd.h
	install -d $(DESTDIR)$(PREFIX)/include $(DESTDIR)$(PREFIX)/lib
	install -m 644 nosd.h $(DESTDIR)$(PREFIX)/include/nosd.h
	install -m 644 libnosd.a $(DESTDIR)$(PREFIX)/lib/libnosd.a

clean:
	rm -f nosd.o libnosd.a nosd_smoke example

.PHONY: all test install clean example
