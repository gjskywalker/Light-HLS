void kernel(int in[8], int out[8]) {
#pragma HLS INTERFACE mode=ap_memory port=in storage_type=ram_1p
#pragma HLS INTERFACE mode=ap_memory port=out storage_type=ram_1p
#pragma HLS LATENCY min=2 max=100
#pragma HLS ALLOCATION instances=mul limit=2 operation
  for(int i=0;i<8;i++) {
#pragma HLS UNROLL factor=2
    out[i]=in[i]*2;
  }
}
