#pragma clang attribute push(__attribute__((no_builtin("memcpy", "memset"))),  \
                             apply_to = function)
// Maybe we can create a stdlib for dynamatic? Creating a select for this is a
// overkill...
#define ABS(x) (x >= 0) ? (x) : (-x)

int kernel_iterative_division(int dividend, int divisor) {
  if (divisor == 0)
    return -1;
  int quotient = 0;
  int sign = ((dividend < 0) ^ (divisor < 0)) ? -1 : 1;

  dividend = ABS(dividend);
  divisor = ABS(divisor);

  while (dividend >= divisor) {
    dividend -= divisor;
    quotient++;
  }
  return (sign == -1) ? -quotient : quotient;
}

int benchmark_main(void) {
  int result[32];

  for (int i = 0; i < 32; ++i)
    result[i] = kernel_iterative_division(127 + 9 * i, 3 + (i & 7));
  unsigned checksum = 2166136261u;
  for (int i = 0; i < 32; ++i)
    checksum = (checksum ^ (unsigned)result[i]) * 16777619u;
  return (int)checksum;
}
#pragma clang attribute pop
