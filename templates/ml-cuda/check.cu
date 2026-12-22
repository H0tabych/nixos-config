#include <cuda_runtime.h>
#include <cstdio>

__global__ void multiply(int *result, int a, int b) {
    *result = a * b;
}

int main() {
    int count = 0;
    if (cudaGetDeviceCount(&count) != cudaSuccess || count < 1) return 1;

    int value = 0;
    int *device = nullptr;
    if (cudaMalloc(&device, sizeof(value)) != cudaSuccess) return 2;

    multiply<<<1, 1>>>(device, 6, 7);
    int status = 0;
    if (cudaGetLastError() != cudaSuccess) {
        status = 3;
    } else if (cudaMemcpy(&value, device, sizeof(value), cudaMemcpyDeviceToHost) != cudaSuccess) {
        status = 4;
    }
    if (cudaFree(device) != cudaSuccess && status == 0) return 5;
    if (status != 0) return status;
    if (value != 42) return 6;

    std::puts("ok");
    return 0;
}
