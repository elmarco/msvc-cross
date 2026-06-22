#include <windows.h>
#include <stdio.h>

int main(void) {
    OSVERSIONINFOW vi = { .dwOSVersionInfoSize = sizeof(vi) };
    SYSTEM_INFO si;
    DWORD len;
    WCHAR name[MAX_COMPUTERNAME_LENGTH + 1];

    GetSystemInfo(&si);
    len = ARRAYSIZE(name);
    GetComputerNameW(name, &len);

    printf("Computer: %ls\n", name);
    printf("Processors: %lu x ", si.dwNumberOfProcessors);
    switch (si.wProcessorArchitecture) {
    case PROCESSOR_ARCHITECTURE_AMD64:  printf("x86_64\n"); break;
    case PROCESSOR_ARCHITECTURE_ARM64:  printf("ARM64\n");  break;
    case PROCESSOR_ARCHITECTURE_INTEL:  printf("x86\n");    break;
    default: printf("arch %u\n", si.wProcessorArchitecture); break;
    }
    printf("Page size: %lu bytes\n", si.dwPageSize);

    MEMORYSTATUSEX mem = { .dwLength = sizeof(mem) };
    GlobalMemoryStatusEx(&mem);
    printf("Memory: %llu MB total, %llu MB free\n",
           mem.ullTotalPhys / (1024 * 1024),
           mem.ullAvailPhys / (1024 * 1024));

    return 0;
}
