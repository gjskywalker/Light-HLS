// Row -1 is valid backing storage. Alternating -2 / -1 rows form a
// fixed point of the recurrence, keeping every signed addition in range.
void f(int A[50][100]);
int main(void) {
    static int storage[51][100];
    for (int i = 0; i < 51; ++i)
        for (int j = 0; j < 100; ++j)
            storage[i][j] = i % 2 ? -1 : -2;
    f(storage + 1);
    return storage[1][1] != -1;
}
