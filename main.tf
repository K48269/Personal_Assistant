provider {
  region = "us-west-2"
}

provider "aws"

provider "aws" {
  alias = "eks"
  region = "us-west-2"
}

module "eks" {
  source = "$${path.module}/eks"
  version = "0.2.0"
  cluster_name = "my-eks-cluster"
  vpc_name = "my-vpc"
  subnet_names = ["subnet-12345678", "subnet-90123456"]
  worker_instance_types = ["t3.medium", "t3.large"]
}
