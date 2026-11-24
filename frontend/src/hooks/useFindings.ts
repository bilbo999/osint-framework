import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { type FindingsQuery, listFindings } from "../services/findings.ts";

export function useFindings(query: FindingsQuery) {
  return useQuery({
    queryKey: ["findings", query],
    queryFn: ({ signal }) => listFindings(query, signal),
    placeholderData: keepPreviousData,
  });
}
