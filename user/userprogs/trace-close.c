/* Fixed syscall workload. TacOS close(0) succeeds without disk I/O. */
#include "user.h"

void main(void) {
    for (int i = 0; i < 100000; i++) {
        assert(close(0) == 0);
    }
}
