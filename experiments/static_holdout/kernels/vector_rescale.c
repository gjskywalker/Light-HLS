#pragma clang attribute push(__attribute__((no_builtin("memcpy", "memset"))),  \
                             apply_to = function)
#define N 1000
void kernel_vector_rescale(int a[N], int c) {
  for (unsigned i = 0; i < N; ++i)
    a[i] = a[i] * c;
}

int benchmark_main(void) {
  int arr[1000];
  for (int i = 0; i < 1000; ++i)
    arr[i] = 1 + ((i * 9) & 127);
  kernel_vector_rescale(arr, 7);
  unsigned checksum = 2166136261u;
  for (int i = 0; i < 1000; ++i)
    checksum = (checksum ^ (unsigned)arr[i]) * 16777619u;
  return (int)checksum;
}
#pragma clang attribute pop
