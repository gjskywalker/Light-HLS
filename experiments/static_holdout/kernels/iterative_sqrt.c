#pragma clang attribute push(__attribute__((no_builtin("memcpy", "memset"))),  \
                             apply_to = function)
int kernel_iterative_sqrt(int n) {
  int low = 0, high = n, mid;
  while (low <= high) {
    // Divide by 2
    mid = ((low + high) >> 1);
    if (mid * mid == n) {
      return mid;
    }
    if (mid * mid < n) {
      low = mid + 1;
    } else {
      high = mid - 1;
    }
  }
  return high;
}

int benchmark_main(void) {
  int result[32];

  for (int i = 0; i < 32; ++i)
    result[i] = kernel_iterative_sqrt(50 + 13 * i);
  unsigned checksum = 2166136261u;
  for (int i = 0; i < 32; ++i)
    checksum = (checksum ^ (unsigned)result[i]) * 16777619u;
  return (int)checksum;
}
#pragma clang attribute pop
