#pragma clang attribute push(__attribute__((no_builtin("memcpy", "memset"))),  \
                             apply_to = function)
#define UNROLL_FACTOR 3

int kernel_factorial(int n) {
  int result = 1;

  while (n >= UNROLL_FACTOR) {
#if UNROLL_FACTOR == 1
    result *= n;
#elif UNROLL_FACTOR == 2
    result *= n * (n - 1);
#elif UNROLL_FACTOR == 3
    result *= n * (n - 1) * (n - 2);
#elif UNROLL_FACTOR == 4
    result *= n * (n - 1) * (n - 2) * (n - 3);
#elif UNROLL_FACTOR == 5
    result *= n * (n - 1) * (n - 2) * (n - 3) * (n - 4);
#else
#error "Unsupported UNROLL_FACTOR. Please define it."
#endif
    n -= UNROLL_FACTOR;
  }

  // Handle remaining numbers
  while (n > 0) {
    result *= n;
    n--;
  }

  return result;
}

int benchmark_main(void) {
  int result[32];

  for (int i = 0; i < 32; ++i)
    result[i] = kernel_factorial(3 + (i & 7));
  unsigned checksum = 2166136261u;
  for (int i = 0; i < 32; ++i)
    checksum = (checksum ^ (unsigned)result[i]) * 16777619u;
  return (int)checksum;
}
#pragma clang attribute pop
