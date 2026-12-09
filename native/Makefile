# 构建布场筛选原生产物 libstagefilter.so
# 用法: make            (产物在 ../stage_ledger/libstagefilter.so)
#       make clean
CC ?= cc
CFLAGS ?= -std=c11 -O3 -Wall -Wextra -fPIC
SRC := stage_filter.c
OUT := ../stage_ledger/libstagefilter.so

.PHONY: all clean

all: $(OUT)

$(OUT): $(SRC)
	$(CC) $(CFLAGS) -shared $(SRC) -o $(OUT)
	@echo "built $(OUT)"

clean:
	rm -f $(OUT)
