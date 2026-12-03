#pragma clang attribute push(__attribute__((no_builtin("memcpy", "memset"))),  \
                             apply_to = function)
#define N 30
//===- video_filter.c - RGB color transformations -----------------*- C -*-===//
//
// Implements the video_filter kernel.
//
//===----------------------------------------------------------------------===//

void kernel_video_filter(int offset, int scale, int pixelR[N][N],
                         int pixelG[N][N], int pixelB[N][N]) {
  for (unsigned row = 0; row < N; row++) {
    for (unsigned col = 0; col < N; col++) {
      pixelR[row][col] = ((pixelR[row][col] - offset) * scale) >> 4;
      pixelB[row][col] = ((pixelB[row][col] - offset) * scale) >> 4;
      pixelG[row][col] = ((pixelG[row][col] - offset) * scale) >> 4;
    }
  }
}

int benchmark_main(void) {
  int red[30][30], green[30][30], blue[30][30];
  for (int i = 0; i < 30; ++i)
    for (int j = 0; j < 30; ++j) {
      red[i][j] = 8 + i + j;
      green[i][j] = 12 + 3 * j;
      blue[i][j] = 17 + 2 * i;
    }
  kernel_video_filter(3, 19, red, green, blue);
  unsigned checksum = 2166136261u;
  for (int i = 0; i < 30; ++i)
    for (int j = 0; j < 30; ++j)
      checksum = (checksum ^ (unsigned)red[i][j]) * 16777619u;
  for (int i = 0; i < 30; ++i)
    for (int j = 0; j < 30; ++j)
      checksum = (checksum ^ (unsigned)green[i][j]) * 16777619u;
  for (int i = 0; i < 30; ++i)
    for (int j = 0; j < 30; ++j)
      checksum = (checksum ^ (unsigned)blue[i][j]) * 16777619u;
  return (int)checksum;
}
#pragma clang attribute pop
