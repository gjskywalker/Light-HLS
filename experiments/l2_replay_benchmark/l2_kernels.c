/* Eight unsigned 32-bit words share one synchronous read port. */

/* lookup_xor */
unsigned l2_dev_01(const unsigned memory[8], unsigned key)
{
    unsigned mask = memory[0];
    unsigned index = (memory[1] ^ key) & 7u;
    unsigned value = memory[index];
    return mask ^ value;
}

/* mix_words */
unsigned l2_dev_02(const unsigned memory[8], unsigned key)
{
    unsigned tail = memory[0];
    unsigned value = memory[1] ^ key;
    value = value * 0x85ebca6bu;
    value ^= value >> 13;
    value *= 0xc2b2ae35u;
    return tail ^ value;
}

/* weighted_sum */
unsigned l2_dev_03(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[0];
    unsigned left = memory[1] * key;
    unsigned right = memory[2] * (key ^ 17u);
    right ^= right >> 16;
    right *= key | 1u;
    return bias + (left ^ right);
}

/* dot_product */
unsigned l2_dev_04(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[0] + key;
    return bias + memory[1] * memory[2] + memory[3] * memory[4];
}

/* bit_extract */
unsigned l2_dev_05(const unsigned memory[8], unsigned key)
{
    unsigned low = memory[0] & 255u;
    unsigned shift = memory[1] & 15u;
    return low | (((memory[2] ^ key) >> shift) << 8);
}

/* ring_mask */
unsigned l2_dev_06(const unsigned memory[8], unsigned key)
{
    unsigned gate = memory[0] & memory[1];
    unsigned x = memory[2] + key;
    return gate ^ (x * x * (x | 1u));
}

/* scale_shift */
unsigned l2_dev_07(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[0], mask = memory[1];
    unsigned x = memory[2] * key;
    return bias + ((x >> (mask & 15u)) * key);
}

/* reciprocal_step */
unsigned l2_dev_08(const unsigned memory[8], unsigned key)
{
    unsigned residual = memory[0], scale = memory[1];
    unsigned x = memory[2] * key;
    return residual - scale * (x * (2u - x));
}

/* horner_eval */
unsigned l2_eval_01(const unsigned memory[8], unsigned key)
{
    unsigned constant = memory[0];
    return ((memory[3] * key + memory[2]) * key + memory[1]) * key + constant;
}

/* table_blend */
unsigned l2_eval_02(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[0], x = memory[1] ^ key, y = memory[2] + key;
    return bias + memory[x & 7u] * memory[y & 7u];
}

/* hamming_distance */
unsigned l2_eval_03(const unsigned memory[8], unsigned key)
{
    unsigned base = memory[0], mask = memory[1];
    unsigned x = memory[2] ^ key;
    x -= (x >> 1) & 0x55555555u;
    x = (x & 0x33333333u) + ((x >> 2) & 0x33333333u);
    x = (x + (x >> 4)) & 0x0f0f0f0fu;
    return base + (((x * 0x01010101u) >> 24) ^ mask);
}

/* quadratic_interp */
unsigned l2_eval_04(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[5], gain = memory[6];
    unsigned y0 = memory[0], y1 = memory[1], y2 = memory[2];
    unsigned t = memory[3] * key;
    return bias + gain * (y0 + t * (y1 - y0 + t * (y2 - 2u * y1 + y0)));
}

/* pointer_walk */
unsigned l2_eval_05(const unsigned memory[8], unsigned key)
{
    unsigned salt = memory[0], base = memory[1];
    unsigned hop = memory[(memory[2] + key) & 7u];
    return salt + (base ^ memory[(hop >> 3) & 7u]);
}

/* phase_filter */
unsigned l2_eval_06(const unsigned memory[8], unsigned key)
{
    unsigned dc = memory[0], a = memory[1], b = memory[2];
    unsigned phase = memory[3] * key;
    return dc + ((phase * (b - a)) >> 12) + a;
}

/* bit_deposit */
unsigned l2_eval_07(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[5], gain = memory[6];
    unsigned hi = memory[0], lo = memory[1];
    unsigned pos = (memory[2] * key) >> 27;
    unsigned mask = 1u << pos;
    return bias + gain * ((hi & ~mask) | ((lo << pos) & mask));
}

/* gradient_energy */
unsigned l2_eval_08(const unsigned memory[8], unsigned key)
{
    unsigned offset = memory[0], p = memory[1], q = memory[2];
    unsigned dx = memory[3] - p, dy = memory[4] - q;
    return offset + key * (dx * dx + dy * dy);
}

/* feistel_round */
unsigned l2_eval_09(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[5], gain = memory[6];
    unsigned left = memory[0], subkey = memory[1], right = memory[2];
    unsigned f = (right + key) * (right ^ subkey);
    return bias + gain * (left ^ ((f >> 9) + (f << 7)));
}

/* stride_gather */
unsigned l2_eval_10(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[0], stride = memory[1];
    unsigned addr = memory[2] * key;
    return bias + memory[addr & 7u] - memory[(addr + stride) & 7u];
}

/* bilinear */
unsigned l2_eval_11(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[5], gain = memory[6];
    unsigned a = memory[0], b = memory[1], c = memory[2], d = memory[3];
    unsigned x = memory[4] * key, y = key >> 8;
    return bias + gain * ((a + x * (b - a)) * (256u - y) + (c + x * (d - c)) * y);
}

/* parity_fold */
unsigned l2_eval_12(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[5], gain = memory[6];
    unsigned tag = memory[0], mask = memory[1], x = memory[2] * key;
    x ^= x >> 16;
    x ^= x >> 8;
    x ^= x >> 4;
    return bias + gain * (tag ^ (mask & (0x6996u >> (x & 15u))));
}

/* decode_delta */
unsigned l2_eval_13(const unsigned memory[8], unsigned key)
{
    unsigned anchor = memory[0], scale = memory[1];
    unsigned code = memory[(memory[2] ^ key) & 7u];
    return anchor + scale * ((code >> 1) ^ (0u - (code & 1u)));
}

/* complex_norm */
unsigned l2_eval_14(const unsigned memory[8], unsigned key)
{
    unsigned noise = memory[0], ar = memory[1], ai = memory[2];
    unsigned br = memory[3], bi = memory[4];
    unsigned re = ar * br - ai * bi, im = ar * bi + ai * br;
    return noise + (re * re + im * im) * key;
}

/* barrel_pair */
unsigned l2_eval_15(const unsigned memory[8], unsigned key)
{
    unsigned bias = memory[5], gain = memory[6];
    unsigned outmask = memory[0], x = memory[1], y = memory[2];
    unsigned s = (memory[3] * key) >> 27;
    return bias + gain * (outmask ^ ((x << s) | (y >> ((0u - s) & 31u))));
}

/* lut_cascade */
unsigned l2_eval_16(const unsigned memory[8], unsigned key)
{
    unsigned end = memory[0], salt = memory[1];
    unsigned a = memory[(memory[2] * key) >> 29];
    unsigned b = memory[(salt ^ a) & 7u];
    return end + ((a ^ b) * key);
}
