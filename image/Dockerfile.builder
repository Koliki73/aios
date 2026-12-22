# Сборочное окружение SparkOS: Debian 12 + live-build
# Используется скриптом build-docker.sh — вручную запускать не нужно.
FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        live-build \
        debootstrap \
        debian-archive-keyring \
        rsync \
        squashfs-tools \
        xorriso \
        genisoimage \
        isolinux \
        syslinux-common \
        syslinux-efi \
        grub-pc-bin \
        grub-efi-amd64-bin \
        grub-efi-amd64-signed \
        shim-signed \
        mtools \
        dosfstools \
        parted \
        gdisk \
        e2fsprogs \
        xz-utils \
        zstd \
        ca-certificates \
        wget \
        curl \
        git \
        file \
        kmod \
        python3 \
        python3-pip \
    && rm -rf /var/lib/apt/lists/*

# Проверка, что критичные инструменты на месте — лучше упасть на сборке образа
# окружения, чем через 40 минут внутри сборки ISO.
RUN for b in lb debootstrap rsync mksquashfs xorriso sgdisk mkfs.ext4 mkfs.vfat \
             grub-install mcopy blkid; do \
        command -v "$b" >/dev/null || { echo "НЕТ: $b"; exit 1; }; \
    done

WORKDIR /build
