#pragma clang attribute push(__attribute__((no_builtin("memcpy", "memset"))),  \
                             apply_to = function)
#define N 101
//===- binary_search.c - Search for integer in array  -------------*- C -*-===//
//
// Implements the binary_search kernel.
//
//===----------------------------------------------------------------------===//

int kernel_binary_search(int search, int a[N]) {
  int evenIdx = -1;
  int oddIdx = -1;

  for (unsigned i = 0; i < N; i += 2) {
    if (a[i] == search) {
      evenIdx = (int)i;
      break;
    }
  }

  for (unsigned i = 1; i < N; i += 2) {
    if (a[i] == search) {
      oddIdx = (int)i;
      break;
    }
  }

  int done = -1;
  if (evenIdx != -1)
    done = evenIdx;
  else if (oddIdx != -1)
    done = oddIdx;

  return done;
}

int benchmark_main(void) {
  int keys[101], result[16];
  for (int i = 0; i < 101; ++i)
    keys[i] = 5 + 3 * i;
  for (int i = 0; i < 16; ++i)
    result[i] = kernel_binary_search(8 + 3 * i, keys);
  unsigned checksum = 2166136261u;
  for (int i = 0; i < 16; ++i)
    checksum = (checksum ^ (unsigned)result[i]) * 16777619u;
  return (int)checksum;
}
#pragma clang attribute pop
