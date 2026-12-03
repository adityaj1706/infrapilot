# Container image for service "web". The runtime is not
# infrastructure, so the image is supplied at apply time, not by the spec.
variable "web_image" {
  type        = string
  description = "Container image (repository:tag or digest) for the web service."
}

# Optional ACM certificate ARN for an HTTPS listener on the web
# load balancer. Leave null for HTTP only; set it to add a :443 listener.
variable "web_certificate_arn" {
  type        = string
  description = "ACM certificate ARN for the web HTTPS listener, or null for HTTP only."
  default     = null
}
