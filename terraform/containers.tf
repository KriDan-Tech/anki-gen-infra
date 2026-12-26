# Add a containers map alongside vms in terraform.tfvars. Example:
# containers = {
#   "anki-ct" = {
#     vm_id            = 230
#     ip               = "192.168.0.230"
#     group            = "servers" # Use app-prod, subway-prod, metrics, dev-nodes or a custom group.
#     nesting          = true # Optional.
#     datastore        = "one-tb-pool" # Optional root disk storage override.
#     template_file_id = "local:vztmpl/<actual-debian-archive>"
#   }
# }
variable "containers" {
  description = "LXC containers in anki-gen-infra. Use an existing template and a free VMID and IPv4 address."
  type = map(object({
    vm_id            = number
    ip               = string
    template_file_id = string
    os_type          = optional(string, "debian")
    group            = optional(string, "servers")
    nesting          = optional(bool)
    cores            = optional(number, 1)
    memory           = optional(number, 512)
    disk_size        = optional(number, 8)
    datastore        = optional(string)
  }))
  default  = {}
  nullable = false

  validation {
    condition     = length(setintersection(keys(var.vms), keys(var.containers))) == 0
    error_message = "VM and container names must be unique in the shared Ansible inventory."
  }

  validation {
    condition = alltrue([
      for ct in var.containers :
      !contains([for vm in var.vms : vm.vm_id], ct.vm_id) &&
      !contains([for vm in var.vms : vm.ip], ct.ip)
    ])
    error_message = "A container VMID or IP conflicts with a VM in anki-gen-infra."
  }

  validation {
    condition = (
      length(distinct([for ct in var.containers : ct.vm_id])) == length(var.containers) &&
      length(distinct([for ct in var.containers : ct.ip])) == length(var.containers)
    )
    error_message = "Each container must have a unique VMID and IP."
  }
}

module "lxc" {
  source   = "../../terraform-modules/lxc"
  for_each = var.containers

  name             = each.key
  vm_id            = each.value.vm_id
  ip               = each.value.ip
  template_file_id = each.value.template_file_id
  os_type          = each.value.os_type
  nesting          = each.value.nesting
  cores            = each.value.cores
  memory           = each.value.memory
  disk_size        = each.value.disk_size

  node_name      = var.node_name
  datastore      = coalesce(each.value.datastore, var.datastore)
  bridge         = var.bridge
  gateway        = var.gateway
  dns            = var.dns
  ssh_public_key = file(var.ssh_public_key)
}
