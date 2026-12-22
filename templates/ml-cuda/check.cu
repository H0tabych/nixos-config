#include <cuda_runtime.h>
#include <cstdio>

__global__ void multiply(int *result, int a, int b) {
    *result = a * b;
}

static int failure(int stage, cudaError_t error) {
    std::fprintf(stderr, "check.cu: %d %d (%s)\n", stage, static_cast<int>(error),
                 cudaGetErrorName(error));
    return stage;
}

int main() {
    int count = 0;
    cudaError_t error = cudaGetDeviceCount(&count);
    if (error != cudaSuccess) return failure(1, error);
    if (count < 1) return failure(1, cudaErrorNoDevice);

    int value = 0;
    int *device = nullptr;
    error = cudaMalloc(&device, sizeof(value));
    if (error != cudaSuccess) return failure(2, error);

    multiply<<<1, 1>>>(device, 6, 7);
    error = cudaGetLastError();
    int stage = 3;
    if (error == cudaSuccess) {
        stage = 4;
        error = cudaMemcpy(&value, device, sizeof(value), cudaMemcpyDeviceToHost);
    }
    cudaError_t cleanup = cudaFree(device);
    if (error != cudaSuccess) return failure(stage, error);
    if (cleanup != cudaSuccess) return failure(5, cleanup);
    if (value != 42) return 6;

    std::puts("ok");
    return 0;
}
