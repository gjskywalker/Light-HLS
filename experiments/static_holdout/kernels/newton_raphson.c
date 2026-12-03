#pragma clang attribute push(__attribute__((no_builtin("memcpy", "memset"))),  \
                             apply_to = function)
//===- newton_raphson.c -------------------------------------------*- C -*-===//
//
// Copied from the description in FPGA '19 paper: This is a hybrid algorithm of
// bisection and the Newton-Raphson method for finding the roots of a function.
// The hybrid algorithm takes a bisection step whenever Newton-Raphson would
// take the solution out of bounds and therefore improves the convergence
// properties of the algorithm over the standard Newton-Raphson method. The
// algorithm contains a for loop with an if-else statement to determine which of
// the two methods to use for a particular data point. Static predication is
// limited by the complex if condition and, as the next loop iteration requires
// the data computed in the current one, it must be scheduled for after the
// condition has been determined
//
//===----------------------------------------------------------------------===//

int kernel_newton_raphson(int rts, int x1, int xh, int df) {
  int i = 0;
  int dx;
  while (i < 100) {
    int f = 2 * rts - 100;
    i++;
    if (f < 0)
      x1 = rts;
    else
      xh = rts;

    int complicatedIfElse = ((rts - x1) * df - f) * ((rts - xh) * df - f) <= 0;
    if (complicatedIfElse) {
      dx = (xh - x1) >> 2;
      rts = x1 + dx;
    } else {
      dx = f >> 2;
      rts -= dx;
    }
  }
  return rts;
}

int benchmark_main(void) {
  int result[24];

  for (int i = 0; i < 24; ++i)
    result[i] = kernel_newton_raphson(22 + i, 3, 94, 3);
  unsigned checksum = 2166136261u;
  for (int i = 0; i < 24; ++i)
    checksum = (checksum ^ (unsigned)result[i]) * 16777619u;
  return (int)checksum;
}
#pragma clang attribute pop
