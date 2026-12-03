#pragma clang attribute push(__attribute__((no_builtin("memcpy", "memset"))),  \
                             apply_to = function)
#define N 1000
//===- threshold.c - Threshold on RGB channels --------------------*- C -*-===//
//
// Implements the threshold kernel.
//
//===----------------------------------------------------------------------===//

void kernel_threshold(int th, int red[N], int green[N], int blue[N]) {
  for (unsigned i = 0; i < N; i++) {
    int sum = red[i] + green[i] + blue[i];
    if (sum <= th) {
      red[i] = 0;
      green[i] = 0;
      blue[i] = 0;
    }
  }
}

int benchmark_main(void) {
  int red[1000], green[1000], blue[1000];
  for (int i = 0; i < 1000; ++i) {
    red[i] = 1 + (i & 31);
    green[i] = 2 + (i & 15);
    blue[i] = 3 + (i & 7);
  }
  kernel_threshold(22, red, green, blue);
  unsigned checksum = 2166136261u;
  for (int i = 0; i < 1000; ++i)
    checksum = (checksum ^ (unsigned)red[i]) * 16777619u;
  for (int i = 0; i < 1000; ++i)
    checksum = (checksum ^ (unsigned)green[i]) * 16777619u;
  for (int i = 0; i < 1000; ++i)
    checksum = (checksum ^ (unsigned)blue[i]) * 16777619u;
  return (int)checksum;
}
#pragma clang attribute pop
