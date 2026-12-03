# Container image for service "api". The runtime is not
# infrastructure, so the image is supplied at apply time, not by the spec.
variable "api_image" {
  type        = string
  description = "Container image (repository:tag or digest) for the api service."
}

# Optional ACM certificate ARN for an HTTPS listener on the api
# load balancer. Leave null for HTTP only; set it to add a :443 listener.
variable "api_certificate_arn" {
  type        = string
  description = "ACM certificate ARN for the api HTTPS listener, or null for HTTP only."
  default     = null
}

# Container image for service "worker". The runtime is not
# infrastructure, so the image is supplied at apply time, not by the spec.
variable "worker_image" {
  type        = string
  description = "Container image (repository:tag or digest) for the worker service."
}

# Optional ACM certificate ARN for an HTTPS listener on the worker
# load balancer. Leave null for HTTP only; set it to add a :443 listener.
variable "worker_certificate_arn" {
  type        = string
  description = "ACM certificate ARN for the worker HTTPS listener, or null for HTTP only."
  default     = null
}
