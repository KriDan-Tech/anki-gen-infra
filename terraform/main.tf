resource "proxmox_virtual_environment_vm" "vm" {
  for_each = var.vms

  name      = each.key
  node_name = var.node_name
  vm_id     = each.value.vm_id

  clone {
    vm_id        = var.template_id
    full         = true
    datastore_id = var.datastore
  }

  agent {
    enabled = false
  }

  cpu {
    cores = each.value.cores
    # x86-64-v3 = v2 + AVX/AVX2/FMA: без AVX колесо paddlepaddle (OCR в source-service) падает
    # с SIGILL «invalid opcode» и роняет сервис. Требует AVX2 у CPU хоста Proxmox (Intel Haswell+/любой Ryzen).
    type  = "x86-64-v3"
  }

  memory {
    dedicated = each.value.memory
  }

  disk {
    datastore_id = coalesce(each.value.datastore, var.datastore)
    interface    = "scsi0"
    size         = each.value.disk
  }

  network_device {
    bridge = var.bridge
  }

  operating_system {
    type = "l26"
  }

  initialization {
    datastore_id = coalesce(each.value.datastore, var.datastore)

    ip_config {
      ipv4 {
        address = "${each.value.ip}/24"
        gateway = var.gateway
      }
    }

    dns {
      servers = [var.dns]
    }

    user_account {
      username = "ansible"
      keys     = [trimspace(file(var.ssh_public_key))]
    }
  }
}

variable "inventory_only_hosts" {
  description = "Hosts managed outside Terraform that should remain in Ansible inventory."
  type = map(object({
    ip    = string
    group = string
  }))
  default  = {}
  nullable = false

  validation {
    condition     = alltrue([for host in var.inventory_only_hosts : can(cidrnetmask("${host.ip}/32"))])
    error_message = "Each inventory-only host needs an IPv4 address without a prefix."
  }
}

locals {
  # Existing playbooks target these group names, regardless of VM or LXC.
  group_aliases = {
    app-prod    = "app-nodes"
    subway-prod = "subway-service"
  }
  managed_hosts = merge(var.vms, var.containers)
  inventory_hosts = {
    for name, host in merge(var.inventory_only_hosts, local.managed_hosts) : name => {
      ip    = host.ip
      group = lookup(local.group_aliases, host.group, host.group)
    }
  }
  inventory_groups = distinct(concat(
    ["app-nodes", "subway-service", "metrics", "dev-nodes"],
    [for host in local.inventory_hosts : host.group]
  ))
}

resource "local_file" "ansible_inventory" {
  filename = "${path.module}/../ansible/inventory.ini"
  content = templatefile("${path.module}/inventory.tftpl", {
    hosts  = local.inventory_hosts
    groups = local.inventory_groups
  })

  lifecycle {
    precondition {
      condition = (
        length(setintersection(keys(local.managed_hosts), keys(var.inventory_only_hosts))) == 0 &&
        length(setintersection(
          [for host in local.managed_hosts : host.ip],
          [for host in var.inventory_only_hosts : host.ip]
        )) == 0
      )
      error_message = "A managed host conflicts with an inventory-only host by name or IP. Check inventory.auto.tfvars."
    }

    precondition {
      condition = alltrue([
        for name, host in local.inventory_hosts :
        can(regex("^[A-Za-z0-9_.-]+$", name)) && can(regex("^[A-Za-z0-9_.-]+$", host.group))
      ])
      error_message = "Inventory host and group names must contain only letters, digits, dots, underscores or hyphens."
    }
  }
}
