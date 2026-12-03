#pragma clang attribute push(__attribute__((no_builtin("memcpy", "memset"))),  \
                             apply_to = function)
#define N 30
void kernel_image_resize(int a[N][N], int c) {
  for (unsigned i = 0; i < N; i++) {
    for (unsigned j = 0; j < N; j++) {
      a[i][j] = c - a[i][j];
    }
  }
}

int benchmark_main(void) {
  int pixels[30][30];
  for (int i = 0; i < 30; ++i)
    for (int j = 0; j < 30; ++j)
      pixels[i][j] = 1 + ((i * 7 + j * 5) & 63);
  kernel_image_resize(pixels, 91);
  unsigned checksum = 2166136261u;
  for (int i = 0; i < 30; ++i)
    for (int j = 0; j < 30; ++j)
      checksum = (checksum ^ (unsigned)pixels[i][j]) * 16777619u;
  return (int)checksum;
}
#pragma clang attribute pop
