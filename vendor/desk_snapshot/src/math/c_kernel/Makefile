CC ?= gcc
CFLAGS ?= -O3 -fPIC -Wall -Wextra -Werror

all: libqueue_gate.so libargon_gate.so

queue_gate_grid.o: queue_gate_grid.c queue_gate_types.h
	$(CC) $(CFLAGS) -c queue_gate_grid.c -o queue_gate_grid.o

queue_gate_scalar.o: queue_gate_scalar.c queue_gate_types.h
	$(CC) $(CFLAGS) -c queue_gate_scalar.c -o queue_gate_scalar.o

queue_gate_avx2.o: queue_gate_avx2.c queue_gate_types.h
	$(CC) $(CFLAGS) -mavx2 -mfma -c queue_gate_avx2.c -o queue_gate_avx2.o

queue_gate_avx512.o: queue_gate_avx512.c queue_gate_types.h
	$(CC) $(CFLAGS) -mavx512f -mavx512vl -mavx512dq -mfma -c queue_gate_avx512.c -o queue_gate_avx512.o

queue_gate_dispatch.o: queue_gate_dispatch.c queue_gate_types.h
	$(CC) $(CFLAGS) -c queue_gate_dispatch.c -o queue_gate_dispatch.o

libqueue_gate.so: queue_gate_grid.o queue_gate_scalar.o queue_gate_avx2.o queue_gate_avx512.o queue_gate_dispatch.o
	$(CC) -shared -o libqueue_gate.so $^ -lm

libargon_gate.so: libqueue_gate.so
	ln -sf libqueue_gate.so libargon_gate.so

bench: libqueue_gate.so bench_queue_gate.c
	$(CC) $(CFLAGS) -mavx2 -mfma -o bench_queue_gate bench_queue_gate.c -L. -lqueue_gate -Wl,-rpath,. -lm

clean:
	rm -f *.o libqueue_gate.so libargon_gate.so bench_queue_gate

.PHONY: all clean bench
